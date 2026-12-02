// Starts the daily Curator on time. GitHub's own cron for it (.github/workflows/curator.yml) ran
// 8 to 20 hours late in November 2026 and sometimes not at all, so a Vercel Schedule (vercel.json,
// "curator-daily") calls this private function, which asks GitHub to run the workflow now.
//
// The workflow does the rest: a "scheduled" run checks whether today's scheduled run already
// succeeded and, if so, does only the free upkeep. So a repeated delivery of this schedule, or
// GitHub's cron arriving too, never pays for a second topic on the same day.
//
// GITHUB_DISPATCH_TOKEN is a fine-grained token for this repository only, with "Actions: read and
// write". It lives only in Vercel's environment.

import { handleSchedule } from '@vercel/schedules';

// Node provides this at run time; declared here so the project needs no Node type package.
declare const process: { env: Record<string, string | undefined> };

const WORKFLOW_URL =
  'https://api.github.com/repos/radiculee/cosmic-quiz-agent/actions/workflows/curator.yml/dispatches';

export const POST = handleSchedule(async (metadata) => {
  const token = process.env['GITHUB_DISPATCH_TOKEN'];
  if (!token) {
    throw new Error('GITHUB_DISPATCH_TOKEN is not set, so the Curator was not started.');
  }
  const response = await fetch(WORKFLOW_URL, {
    method: 'POST',
    headers: {
      Accept: 'application/vnd.github+json',
      Authorization: `Bearer ${token}`,
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'cosmic-quiz-curator-trigger',
    },
    body: JSON.stringify({ ref: 'main', inputs: { command: 'scheduled' } }),
    signal: AbortSignal.timeout(15_000),
  });
  if (!response.ok) {
    // A thrown error shows as a failed run in the schedule's history; schedules are not retried.
    const detail = (await response.text()).slice(0, 300);
    throw new Error(`GitHub did not start the Curator: ${response.status} ${detail}`);
  }
  console.log(
    `Started the Curator for ${metadata.scheduledAt.toISOString()} (run ${metadata.executionId}).`,
  );
});
