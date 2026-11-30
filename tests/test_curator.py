"""The Curator's planning, dollar cap, storage and news discovery: an in-memory bank and scripted
models, no network and no paid calls."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent.config import Settings
from agent.console import slugify
from agent.llm import LLMError, Usage
from agent.schemas import Difficulty, ItemRecord, Mode, Status
from agent.store import (
    CuratorSummary,
    CuratorTrigger,
    ItemPayload,
    JobKey,
    MissingSlot,
    PurgeCounts,
    RecordedIds,
    StoreError,
    TopicRef,
    build_payload,
    job_key,
)
from agent.tools import ToolContext
from agent.tools.feeds import parse_rss
from curator import pipeline
from curator.__main__ import (
    FILL_CAP_USD,
    _parser,
    _positive_float,
    _positive_int,
    _tell_workflow,
    _topics_of,
    command_daily,
    command_fill,
    command_upkeep,
    report_missing,
)
from curator.discover import (
    Discovery,
    News,
    NewsPick,
    build_prompt,
    choose,
    discover,
    read_news,
)
from curator.pipeline import (
    MAX_SLOT_ATTEMPTS,
    Budget,
    Curator,
    Job,
    estimate,
    job_cost_limit,
    open_jobs,
    plan_jobs,
    run_jobs,
)
from curator.topics import BUILD_TOPICS, FILL_TOPICS, NEWS_RETIRE_DAYS
from evals.topics import TOPICS as EVAL_TOPICS
from tests.conftest import FakeLLM, FakeWeb
from tests.test_store import quiz_record

QUASARS = TopicRef(name="Quasars", kind="evergreen")
MAGNETARS = TopicRef(name="Magnetars", kind="evergreen")


class MemoryStore:
    """The `Store` interface in memory, with switches to simulate failures."""

    def __init__(self, attempted: set[JobKey] | None = None) -> None:
        self.attempted = attempted or set()
        self.payloads: list[ItemPayload] = []
        self.curator_runs: dict[int, CuratorSummary | None] = {}
        self.started: list[tuple[CuratorTrigger, tuple[str, ...], float]] = []
        self.existing: list[TopicRef] = []
        self.missing: list[MissingSlot] = []
        self.fail_writes = False
        self.fail_retire = False
        self.retired = 0
        self.purges = 0
        self.fail_purge = False

    def start_curator_run(
        self, trigger: CuratorTrigger, topics: Sequence[str], dollar_cap: float
    ) -> int:
        run_id = len(self.curator_runs) + 1
        self.curator_runs[run_id] = None
        self.started.append((trigger, tuple(topics), dollar_cap))
        return run_id

    def finish_curator_run(self, curator_run_id: int, summary: CuratorSummary) -> None:
        self.curator_runs[curator_run_id] = summary

    def record_item(self, payload: ItemPayload) -> RecordedIds:
        if self.fail_writes:
            raise StoreError("connection refused")
        known = [p.run.client_id for p in self.payloads]
        if payload.run.client_id in known:
            run_id = known.index(payload.run.client_id) + 1
            return RecordedIds(topic_id=1, run_id=run_id, item_id=None, duplicate=True)
        self.payloads.append(payload)
        return RecordedIds(topic_id=1, run_id=len(self.payloads), item_id=None)

    def attempted_jobs(self, topics: Sequence[str]) -> set[JobKey]:
        return self.attempted

    def missing_slots(self) -> list[MissingSlot]:
        return self.missing

    def topics(self) -> list[TopicRef]:
        return self.existing

    def retire_stale(self) -> int:
        if self.fail_retire:
            raise RuntimeError("database went away")
        return self.retired

    def purge_visitor_hashes(self) -> PurgeCounts:
        if self.fail_purge:
            raise StoreError("POST /rpc/purge_visitor_hashes: HTTP 404", 404)
        self.purges += 1
        return PurgeCounts(runs=2, rate_limit_windows=5, reports=1)


def record_with(status: Status | None, cost: float = 0.03) -> ItemRecord:
    record = quiz_record()
    run = record.run.model_copy(update={"cost_usd": cost})
    if status is None:
        run = run.model_copy(update={"answer": None, "outcome": "no_answer"})
    return record.model_copy(update={"run": run, "status": status})


def test_build_topics_are_thirty_and_distinct_from_the_eval_set() -> None:
    assert len(BUILD_TOPICS) == 30
    assert len({t.casefold() for t in BUILD_TOPICS}) == 30
    assert not {t.casefold() for t in BUILD_TOPICS} & {t.casefold() for t in EVAL_TOPICS}


def test_fill_topics_are_thirty_and_none_is_a_build_topic() -> None:
    assert len(FILL_TOPICS) == 30
    assert len({t.casefold() for t in FILL_TOPICS}) == 30
    assert not {t.casefold() for t in FILL_TOPICS} & {t.casefold() for t in BUILD_TOPICS}


def test_plan_runs_every_mode_and_difficulty_and_skips_attempted_jobs() -> None:
    attempted = {job_key("QUASARS", "quiz", "easy")}

    jobs, skipped = plan_jobs([QUASARS, MAGNETARS], attempted)

    assert skipped == 1 and len(jobs) == 11
    assert [job.topic.name for job in jobs[:5]] == ["Quasars"] * 5  # topic by topic
    typical, worst = estimate(jobs, Settings())
    assert 0 < typical < worst
    assert worst == pytest.approx(11 * job_cost_limit(Settings()))


def test_budget_reserves_the_worst_case_and_settles_the_actual_cost() -> None:
    budget = Budget(0.12)

    assert budget.try_reserve(0.045) and budget.try_reserve(0.045)
    assert not budget.try_reserve(0.045)
    budget.settle(0.045, 0.02)
    assert budget.try_reserve(0.045)
    assert budget.spent_usd == pytest.approx(0.02)


def test_run_jobs_stops_at_the_cap_and_survives_a_crashing_job() -> None:
    jobs, _ = plan_jobs([QUASARS], set())
    done: list[tuple[Job, object]] = []

    def work(job: Job) -> ItemRecord:
        if job.difficulty == "medium" and job.mode == "learn":
            raise RuntimeError("bug")
        return record_with("published", cost=0.03)

    # Each job reserves its limit of $0.05: the crash counts at the limit, the others at their
    # cost ($0.03 agent plus $0.004 verifier).
    budget = Budget(0.15)
    ran, stopped = run_jobs(jobs, work, lambda j, o: done.append((j, o)), budget, 1, 0.05)

    assert ran == len(done) == 3 < len(jobs)
    assert stopped is not None and "dollar cap" in stopped
    assert any(isinstance(outcome, RuntimeError) for _, outcome in done)
    assert budget.spent_usd == pytest.approx(0.034 + 0.05 + 0.034)
    assert budget.spent_usd <= budget.cap_usd


def test_ctrl_c_stops_new_jobs_and_keeps_the_finished_ones() -> None:
    jobs, _ = plan_jobs([QUASARS], set())
    done: list[tuple[Job, object]] = []

    def work(job: Job) -> ItemRecord:
        if job == jobs[1]:
            raise KeyboardInterrupt
        return record_with("published")

    _, stopped = run_jobs(jobs, work, lambda j, o: done.append((j, o)), Budget(6.0), 1, 0.17)

    assert stopped is not None and stopped.startswith("interrupted")
    assert [job for job, _ in done] == [jobs[0]]
    assert "4 jobs not started" in stopped


def make_curator(store: MemoryStore, tmp_path: Path, settings: Settings) -> Curator:
    return Curator(store, FakeLLM(), None, settings, tmp_path / "pending", say=lambda _m: None)


def test_curator_stores_every_run_and_records_the_totals(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    statuses: list[Status | None] = [
        "published",
        "review",
        "discarded",
        None,
        "published",
        "review",
    ]
    monkeypatch.setattr(pipeline, "produce", lambda *_args: record_with(statuses.pop(0)))
    store = MemoryStore()
    store.retired = 2
    curator = make_curator(store, tmp_path, settings)
    jobs, skipped = curator.plan([QUASARS])

    summary = curator.run("build", [QUASARS], jobs, skipped, Budget(6.0), workers=1)

    assert len(store.payloads) == 6
    assert sum(1 for p in store.payloads if p.item is None) == 1
    assert {p.run.curator_run_id for p in store.payloads} == {1}
    assert (summary.published, summary.review, summary.discarded, summary.no_item) == (2, 2, 1, 1)
    assert summary.retired == 2 and summary.jobs_run == 6 and summary.stopped_reason is None
    assert summary.anthropic_cost_usd > 0 and summary.typesafe_cost_usd > 0
    assert store.curator_runs[1] == summary
    assert list((tmp_path / "pending").glob("*.json")) == []


def test_unstored_runs_wait_on_disk_and_are_sent_by_the_next_run(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "produce", lambda *_args: record_with("published"))
    store = MemoryStore()
    store.fail_writes = True
    curator = make_curator(store, tmp_path, settings)
    jobs, _ = curator.plan([QUASARS])

    curator.run("build", [QUASARS], jobs[:2], 0, Budget(6.0), workers=1)
    assert len(list((tmp_path / "pending").glob("*.json"))) == 2

    store.fail_writes = False
    assert curator.flush_pending() == 2
    assert len(store.payloads) == 2
    assert list((tmp_path / "pending").glob("*.json")) == []


# --- Discover ---------------------------------------------------------------------------------

NOW = datetime(2026, 10, 2, tzinfo=UTC)
LINK = "https://science.nasa.gov/missions/webb/cats-paw/"
RSS = f"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<item><title>Webb sees the Cat's Paw Nebula</title><link>{LINK}</link>
<pubDate>Wed, 01 Oct 2026 12:00:00 GMT</pubDate><description>A new image.</description></item>
<item><title>Budget update</title><link>https://www.nasa.gov/budget/</link>
<pubDate>Wed, 01 Oct 2026 10:00:00 GMT</pubDate><description>Money.</description></item>
</channel></rss>"""


def test_read_news_merges_feeds_and_skips_a_broken_one(web: FakeWeb, ctx: ToolContext) -> None:
    web.add_text("https://science.nasa.gov/feed/", RSS, content_type="application/rss+xml")
    web.add_text("https://www.nasa.gov/news-release/feed/", RSS, content_type="application/rss+xml")
    notes: list[str] = []

    news = read_news(ctx, notes.append)

    assert [item.link for item in news.items] == [LINK, "https://www.nasa.gov/budget/"]
    assert len(notes) == 3  # the three ESA feeds are not routed in the fake web
    assert news.feeds_read == 2 and news.feeds == 5
    assert [problem.split(":")[0] for problem in news.problems] == [
        "ESA Space Science",
        "ESA/Webb news",
        "ESA/Hubble news",
    ]


@pytest.mark.parametrize(
    "body",
    [
        '<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>',
        # An Atom feed is valid XML, but parse_rss reads only RSS 2.0 <item> elements.
        '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><entry>'
        "<title>Webb sees the Cat's Paw</title>"
        '<link href="https://science.nasa.gov/missions/webb/cats-paw/"/></entry></feed>',
    ],
)
def test_read_news_reports_a_feed_that_gives_no_items(
    body: str, web: FakeWeb, ctx: ToolContext
) -> None:
    web.add_text("https://science.nasa.gov/feed/", body, content_type="application/rss+xml")
    web.add_text("https://www.nasa.gov/news-release/feed/", RSS, content_type="application/rss+xml")
    notes: list[str] = []

    news = read_news(ctx, notes.append)

    assert news.feeds_read == 1
    assert any(
        problem.startswith("NASA Science:") and "no items" in problem for problem in news.problems
    )
    assert any(note.startswith("Feed skipped (NASA Science)") for note in notes)


def test_choose_rejects_invented_links_other_domains_and_known_topics(ctx: ToolContext) -> None:
    web_items = parse_rss(RSS)
    picks = [
        NewsPick(topic="An invented story", link="https://science.nasa.gov/made-up/", why="x"),
        NewsPick(topic="Quasars", link=LINK, why="x"),
        NewsPick(topic="  Webb's image of   the Cat's Paw Nebula ", link=LINK, why="x"),
    ]

    topic, notes = choose(picks, web_items, [QUASARS], ctx, NOW)

    assert topic is not None
    assert topic.name == "Webb's image of the Cat's Paw Nebula"
    assert topic.kind == "news" and topic.lead_url == LINK
    assert topic.retire_after == NOW + timedelta(days=NEWS_RETIRE_DAYS)
    assert len(notes) == 2


def test_choose_rejects_an_article_already_used_under_another_name(ctx: ToolContext) -> None:
    used = TopicRef(name="Webb sees the Cat's Paw", kind="news", lead_url=LINK)
    picks = [NewsPick(topic="The Cat's Paw Nebula seen by Webb", link=LINK, why="x")]

    topic, notes = choose(picks, parse_rss(RSS), [used], ctx, NOW)

    assert topic is None and "already used" in notes[0]


def test_choose_skips_a_pick_with_the_when_the_bank_has_the_name_without(
    ctx: ToolContext,
) -> None:
    known = TopicRef(name="Cat's Paw Nebula", kind="evergreen")
    picks = [NewsPick(topic="The Cat's Paw Nebula", link=LINK, why="x")]

    topic, notes = choose(picks, parse_rss(RSS), [known], ctx, NOW)

    assert topic is None
    assert notes == ['skipped "The Cat\'s Paw Nebula": already in the bank']


def test_choose_skips_a_pick_without_the_when_the_bank_has_the_name_with(
    ctx: ToolContext,
) -> None:
    known = TopicRef(name="The Cat's Paw Nebula", kind="evergreen")
    picks = [NewsPick(topic="Cat's Paw Nebula", link=LINK, why="x")]

    topic, notes = choose(picks, parse_rss(RSS), [known], ctx, NOW)

    assert topic is None
    assert notes == ['skipped "Cat\'s Paw Nebula": already in the bank']


def test_discover_uses_one_structured_call_and_logs_its_cost(
    ctx: ToolContext, settings: Settings
) -> None:
    items = parse_rss(RSS)
    llm = FakeLLM(
        json_replies=[{"picks": [{"topic": "The Cat's Paw Nebula", "link": LINK, "why": "x"}]}]
    )

    found = discover(items, [QUASARS], llm, settings, ctx, NOW)

    assert found.topic is not None and found.topic.name == "The Cat's Paw Nebula"
    assert found.cost_usd > 0
    assert "Quasars" in llm.json_prompts[0] and LINK in llm.json_prompts[0]
    assert discover([], [], llm, settings, ctx, NOW).topic is None


def test_the_run_row_is_finished_even_when_the_run_crashes(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "produce", lambda *_args: record_with("published"))
    store = MemoryStore()
    store.fail_retire = True
    curator = make_curator(store, tmp_path, settings)
    jobs, _ = curator.plan([QUASARS])

    with pytest.raises(RuntimeError):
        curator.run("build", [QUASARS], jobs[:1], 0, Budget(6.0), workers=1)

    summary = store.curator_runs[1]
    assert summary is not None and summary.jobs_run == 1 and summary.published == 1
    assert summary.stopped_reason is not None and summary.stopped_reason.startswith("crashed")


def test_a_payload_sent_twice_is_stored_once() -> None:
    store = MemoryStore()
    payload = build_payload(record_with("published"), QUASARS, "curator", 1)

    store.record_item(payload)

    assert store.record_item(payload).duplicate
    assert len(store.payloads) == 1


def test_an_unreadable_pending_file_is_set_aside(tmp_path: Path, settings: Settings) -> None:
    pending = tmp_path / "pending"
    pending.mkdir()
    (pending / "20261002T000000Z-quiz-easy-quasars.json").write_text("{truncated", encoding="utf-8")
    curator = make_curator(MemoryStore(), tmp_path, settings)

    assert curator.flush_pending() == 0
    assert list(pending.glob("*.json")) == []
    assert len(list((pending / "corrupt").glob("*.json"))) == 1


def test_slugify_makes_short_file_safe_names() -> None:
    assert (
        slugify("Webb's image of the Cat's Paw Nebula!") == "webb-s-image-of-the-cat-s-paw-nebula"
    )
    assert slugify("***") == "topic"


def test_a_billed_topic_choice_that_fails_still_logs_its_cost(
    ctx: ToolContext, settings: Settings
) -> None:
    cut_off = LLMError("structured output stopped early (max_tokens)", Usage(output_tokens=1024))
    llm = FakeLLM(json_replies=[cut_off])

    found = discover(parse_rss(RSS), [], llm, settings, ctx, NOW)

    assert found.topic is None and found.call_failed
    assert found.cost_usd == pytest.approx(1024 * 5 / 1_000_000)


def test_a_topic_choice_with_no_feed_items_is_not_a_failed_call(
    ctx: ToolContext, settings: Settings
) -> None:
    assert not discover([], [], FakeLLM(), settings, ctx, NOW).call_failed


def test_a_result_that_cannot_be_saved_is_kept_on_disk(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "produce", lambda *_args: record_with("published"))

    def broken(*_args: object) -> None:
        raise ValueError("cannot build the payload")

    monkeypatch.setattr(pipeline, "build_payload", broken)
    store = MemoryStore()
    curator = make_curator(store, tmp_path, settings)
    jobs, _ = curator.plan([QUASARS])

    summary = curator.run("build", [QUASARS], jobs[:2], 0, Budget(6.0), workers=2)

    assert summary.jobs_run == 2 and summary.published == 2
    assert len(list((tmp_path / "pending" / "unsaved").glob("*.json"))) == 2


def test_a_payload_the_bank_refuses_is_set_aside_not_resent(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "produce", lambda *_args: record_with("published"))
    store = MemoryStore()

    def refuse(_payload: ItemPayload) -> RecordedIds:
        raise StoreError("HTTP 400 violates check constraint", 400)

    monkeypatch.setattr(store, "record_item", refuse)
    curator = make_curator(store, tmp_path, settings)
    jobs, _ = curator.plan([QUASARS])

    curator.run("build", [QUASARS], jobs[:1], 0, Budget(6.0), workers=1)

    pending = tmp_path / "pending"
    assert list(pending.glob("*.json")) == []
    assert len(list((pending / "rejected").glob("*.json"))) == 1
    assert len(list((pending / "rejected").glob("*.reason.txt"))) == 1


def test_a_broken_console_never_stops_a_run(tmp_path: Path, settings: Settings) -> None:
    def broken_pipe(_message: str) -> None:
        raise BrokenPipeError

    curator = Curator(MemoryStore(), FakeLLM(), None, settings, tmp_path, say=broken_pipe)

    curator.say("still running")


def slot(
    topic: TopicRef,
    mode: Mode,
    difficulty: Difficulty,
    attempts: int = 1,
    in_review: bool = False,
) -> MissingSlot:
    return MissingSlot(
        topic=topic, mode=mode, difficulty=difficulty, attempts=attempts, in_review=in_review
    )


def test_open_jobs_retry_missing_slots_until_review_or_the_try_limit() -> None:
    news = TopicRef(name="The Cat's Paw Nebula", kind="news", lead_url=LINK)
    slots = [
        slot(QUASARS, "learn", "hard", attempts=0),  # cut off by a search's clock: never tried
        slot(QUASARS, "quiz", "easy", in_review=True),  # waits for a person
        slot(QUASARS, "quiz", "hard", attempts=MAX_SLOT_ATTEMPTS),  # out of tries
        slot(news, "learn", "easy", attempts=MAX_SLOT_ATTEMPTS - 1),
        slot(news, "quiz", "medium"),
    ]

    jobs = open_jobs(slots)

    assert [(job.topic.name, job.mode, job.difficulty) for job in jobs] == [
        ("Quasars", "learn", "hard"),
        ("The Cat's Paw Nebula", "learn", "easy"),
        ("The Cat's Paw Nebula", "quiz", "medium"),
    ]
    assert jobs[1].topic.lead_url == LINK  # a news topic keeps its article
    assert len(open_jobs(slots, limit=2)) == 2
    assert _topics_of(jobs) == [QUASARS, news]


def test_report_missing_names_completed_topics_and_what_is_left() -> None:
    lines: list[str] = []
    before = [slot(QUASARS, "learn", "hard"), slot(MAGNETARS, "quiz", "easy")]
    after = [
        slot(MAGNETARS, "quiz", "easy", attempts=MAX_SLOT_ATTEMPTS),
        slot(MAGNETARS, "quiz", "hard", in_review=True),
    ]

    report_missing(before, after, lines.append)

    text = "\n".join(lines)
    assert "Now on every level: 1 more topic(s).\n  Quasars" in text
    assert "2 slot(s) on 1 topic(s)" in text
    assert "0 to retry, 1 in review" in text and "1 out of tries" in text
    assert "Magnetars: quiz easy (out of tries, 3), quiz hard (in review)" in text

    lines.clear()
    report_missing(before, [], lines.append)
    assert lines[-1] == "No slot is missing: every listed topic is on every level."


def test_cli_numbers_must_be_positive() -> None:
    assert _positive_int("3") == 3
    with pytest.raises(argparse.ArgumentTypeError):
        _positive_int("0")
    with pytest.raises(argparse.ArgumentTypeError):
        _positive_float("-1")


def test_custom_topics_stay_out_of_the_news_prompt() -> None:
    topics = [
        TopicRef(name="Player typed topic", kind="custom"),
        TopicRef(name="Comet news", kind="news"),
        TopicRef(name="Auroras", kind="evergreen"),
    ]

    prompt = build_prompt([], topics)

    assert "Comet news" in prompt and "Auroras" in prompt
    assert "Player typed topic" not in prompt


def test_upkeep_stores_left_over_runs_and_retires_without_any_model(
    tmp_path: Path,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = MemoryStore()
    store.retired = 3
    pending = tmp_path / "curator" / "pending"
    pending.mkdir(parents=True)
    payload = build_payload(record_with("published"), QUASARS, "curator", 1)
    (pending / "left-over.json").write_text(payload.model_dump_json(), encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # upkeep must not need it
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    upkeep_settings = settings.model_copy(update={"runs_dir": str(tmp_path)})
    status = command_upkeep(argparse.Namespace(), upkeep_settings, store)  # type: ignore[arg-type]

    assert status == 0
    assert len(store.payloads) == 1 and not list(pending.glob("*.json"))
    out = capsys.readouterr().out
    assert "retired 3 stale item(s)" in out
    # The visitor hashes past their time are cleared every day (SECURITY_AUDIT.md S13).
    assert store.purges == 1
    assert "cleared 2 live-run and 1 report visitor hash(es); deleted 5 old" in out


def test_fill_runs_its_topics_as_a_build_and_skips_jobs_already_run(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MemoryStore(attempted={job_key("Space oceans", "quiz", "easy")})
    curator = make_curator(store, tmp_path, settings)
    monkeypatch.setattr("curator.__main__._curator", lambda *_args: curator)
    monkeypatch.setattr(pipeline, "produce", lambda *_args: record_with("published", cost=0.02))
    args = argparse.Namespace(cap=FILL_CAP_USD, workers=1, yes=True)

    status = command_fill(args, settings, store)  # type: ignore[arg-type]

    assert status == 0
    assert store.started == [("build", FILL_TOPICS, 5.00)]
    assert len(store.payloads) == 179  # 30 topics x 6, less the one already run
    assert {payload.topic.kind for payload in store.payloads} == {"evergreen"}


def test_fill_spends_nothing_when_its_cost_is_declined(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MemoryStore()
    curator = make_curator(store, tmp_path, settings)
    monkeypatch.setattr("curator.__main__._curator", lambda *_args: curator)
    monkeypatch.setattr("curator.__main__.confirm", lambda *_args: False)
    args = argparse.Namespace(cap=FILL_CAP_USD, workers=1, yes=False)

    status = command_fill(args, settings, store)  # type: ignore[arg-type]

    assert status == 1
    assert not store.started and not store.payloads


def test_fill_is_capped_at_its_approved_five_dollars_by_default() -> None:
    assert _parser().parse_args(["fill"]).cap == 5.00
    assert _parser().parse_args(["fill", "--cap", "1.5", "--yes"]).cap == 1.5


def test_the_workflow_never_runs_the_fill() -> None:
    workflow = (Path(__file__).parent.parent / ".github" / "workflows" / "curator.yml").read_text(
        encoding="utf-8"
    )

    assert "curator fill" not in workflow


def refused_job() -> ItemRecord:
    """A job whose model calls never worked: no item, and nothing spent."""
    return record_with(None, cost=0.0).model_copy(update={"verification": None})


ALL_FEEDS_READ = News(items=[], problems=[], feeds=5)
NO_FEED_READ = News(
    items=[],
    problems=[f"Feed {n}: https://example.org/{n} returned HTTP 404." for n in range(5)],
    feeds=5,
)


def run_daily(
    store: MemoryStore,
    discovery: Discovery,
    job: Callable[[], ItemRecord],
    tmp_path: Path,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    news: News = ALL_FEEDS_READ,
) -> int:
    # This curator prints what it says, so tests can read the run's log from stdout.
    curator = Curator(store, FakeLLM(), None, settings, tmp_path / "pending", say=print)
    monkeypatch.setattr("curator.__main__._curator", lambda *_args: curator)
    monkeypatch.setattr("curator.__main__.read_news", lambda *_args: news)
    monkeypatch.setattr("curator.__main__.discover", lambda *_args: discovery)
    monkeypatch.setattr(pipeline, "produce", lambda *_args: job())
    args = argparse.Namespace(cap=0.40, workers=1, yes=True)
    return command_daily(args, settings, store)  # type: ignore[arg-type]


def test_daily_fails_when_a_refused_key_stops_every_job(
    tmp_path: Path,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = MemoryStore()
    found = Discovery(topic=QUASARS)

    status = run_daily(store, found, refused_job, tmp_path, settings, monkeypatch)

    assert status == 1
    assert "Every model call failed" in capsys.readouterr().out
    assert store.purges == 1  # the visitor hashes are still cleared


def test_daily_fails_when_jobs_spend_nothing_after_a_paid_topic_choice(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Discovery(topic=QUASARS, cost_usd=0.003)

    status = run_daily(MemoryStore(), found, refused_job, tmp_path, settings, monkeypatch)

    assert status == 1


def test_daily_fails_when_the_topic_choice_is_refused_and_there_are_no_jobs(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Discovery(topic=None, call_failed=True)

    status = run_daily(MemoryStore(), found, refused_job, tmp_path, settings, monkeypatch)

    assert status == 1


@pytest.mark.parametrize(
    "found",
    [
        Discovery(topic=None),  # no news worth a topic, and no gaps
        Discovery(topic=None, call_failed=True, cost_usd=0.005),  # billed, so the key works
    ],
)
def test_daily_stays_green_with_no_jobs_when_the_model_was_reached_or_not_needed(
    found: Discovery, tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = run_daily(MemoryStore(), found, refused_job, tmp_path, settings, monkeypatch)

    assert status == 0


def test_daily_stays_green_when_jobs_make_no_item_but_reach_the_model(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Discovery(topic=QUASARS)

    status = run_daily(
        MemoryStore(), found, lambda: record_with(None), tmp_path, settings, monkeypatch
    )

    assert status == 0


def test_daily_stays_green_and_tells_the_workflow_when_only_the_topic_choice_failed(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = Discovery(topic=QUASARS, call_failed=True)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    status = run_daily(
        MemoryStore(),
        found,
        lambda: record_with("published", cost=0.01),
        tmp_path,
        settings,
        monkeypatch,
    )

    assert status == 0
    assert "published=6" in output.read_text(encoding="utf-8")


def test_daily_fails_when_no_feed_can_be_read_and_nothing_is_published(
    tmp_path: Path,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    found = Discovery(topic=None, notes=["no feed items could be read"])

    status = run_daily(
        MemoryStore(), found, refused_job, tmp_path, settings, monkeypatch, news=NO_FEED_READ
    )

    out = capsys.readouterr().out
    assert status == 1
    assert "Feeds: 0 of 5 read." in out
    assert "::error::No news feed could be read" in out
    assert out.count("::warning::Feed skipped: ") == 5


def test_daily_stays_green_without_feeds_when_it_published(
    tmp_path: Path, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing slots on listed topics still run with no feed; a green run lets the site rebuild.
    found = Discovery(topic=QUASARS)

    status = run_daily(
        MemoryStore(),
        found,
        lambda: record_with("published", cost=0.01),
        tmp_path,
        settings,
        monkeypatch,
        news=NO_FEED_READ,
    )

    assert status == 0


def test_daily_warns_about_a_skipped_feed_only_in_github_actions(
    tmp_path: Path,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    one_down = News(items=[], problems=["ESA Space Science: 100% gone\nfor good"], feeds=5)

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    run_daily(
        MemoryStore(),
        Discovery(topic=None),
        refused_job,
        tmp_path,
        settings,
        monkeypatch,
        news=one_down,
    )
    local = capsys.readouterr().out
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    status = run_daily(
        MemoryStore(),
        Discovery(topic=None),
        refused_job,
        tmp_path / "ci",
        settings,
        monkeypatch,
        news=one_down,
    )
    actions = capsys.readouterr().out

    assert status == 0
    assert "Feeds: 4 of 5 read." in local and "::warning::" not in local
    assert "::warning::Feed skipped: ESA Space Science: 100%25 gone%0Afor good" in actions


def test_daily_clears_visitor_hashes_even_when_it_stops_early(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = MemoryStore()
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)  # daily stops: it needs Jev

    status = command_daily(argparse.Namespace(), settings, store)  # type: ignore[arg-type]

    assert status == 1 and store.purges == 1
    assert "the Curator needs Jev" in capsys.readouterr().out


def test_a_failed_purge_fails_the_scheduled_run(
    tmp_path: Path, settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    store = MemoryStore()
    store.fail_purge = True
    upkeep_settings = settings.model_copy(update={"runs_dir": str(tmp_path)})

    status = command_upkeep(argparse.Namespace(), upkeep_settings, store)  # type: ignore[arg-type]

    assert status == 1
    assert "Visitor hashes were not cleared" in capsys.readouterr().out


def test_a_run_tells_the_workflow_how_many_items_it_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "github_output"
    output.write_text("command=daily\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    _tell_workflow(3)

    assert output.read_text(encoding="utf-8") == "command=daily\npublished=3\n"


def test_outside_actions_a_run_writes_no_step_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.chdir(tmp_path)

    _tell_workflow(3)

    assert list(tmp_path.iterdir()) == []


def test_the_workflow_rebuilds_the_site_once_after_the_images_and_only_when_published() -> None:
    workflow = (Path(__file__).parent.parent / ".github" / "workflows" / "curator.yml").read_text(
        encoding="utf-8"
    )
    curator = workflow.index("- name: Run the Curator")
    images = workflow.index("- name: Fill topic images")
    deploy = workflow.index("- name: Rebuild the site's prerendered pages")
    assert curator < images < deploy
    assert "id: curator" in workflow[curator:images]
    step = workflow[deploy:]
    assert "steps.curator.outputs.published" in step
    assert "secrets.VERCEL_DEPLOY_HOOK_URL" in step
    # The hook's URL is a secret: it is passed in the environment, never printed.
    assert 'echo "$VERCEL_DEPLOY_HOOK_URL' not in step
