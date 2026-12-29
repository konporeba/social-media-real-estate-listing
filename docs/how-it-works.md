[← Back to the README](../README.md)

# How it works

Every run goes through the same five steps. The dashboard shows them live, and each step leaves a line in the activity log.

- [1. Discover](#1-discover)
- [2. Write](#2-write)
- [3. Check](#3-check)
- [4. Review](#4-review)
- [5. Publish](#5-publish)
- [Looking after itself](#looking-after-itself)
- [Under the hood](#under-the-hood)

## 1. Discover

The first agent reads the listing pages on `dprealestate.es` and collects flats and houses for sale. It leaves out Costa Blanca and Costa Cálida, removes everything that was posted before, and picks one of the rest at random. No AI is needed here.

You can skip this step by starting a run with a link to the property you want.

If there is nothing new to post, the run stops, says so, and sends an email alert.

## 2. Write

1. A separate browser opens the listing and reads the title, price, area, rooms, description and features.
2. The main photo is resized to 1440 pixels at most, and hidden data such as location is removed from the file. If Instagram would not accept its shape, a version with a soft blurred border is made, so nothing gets cropped.
3. Claude writes all three posts in one go.

| Platform  | Tone                        | Link                   | Hashtags |
| --------- | --------------------------- | ---------------------- | :------: |
| Facebook  | Warm, tells a story         | In the post            |   3–5    |
| Instagram | Short lines, very visual    | "Link w bio"           |   3–5    |
| LinkedIn  | Professional, to the point  | In the post            |   0–3    |

The writing instructions allow only facts from the listing. They live in the database, so they can be changed without a new release. The first version comes from [`content_v1.md`](../backend/prompts/content_v1.md).

## 3. Check

Plain code goes through each draft:

- It has 400 to 1,200 characters.
- The price matches the listing.
- The link is there (Facebook and LinkedIn).
- The number of hashtags is right.
- The kind of property and the agency's contact line are there.
- No unfinished placeholders such as `[city]` are left in.

If something is wrong, the draft goes back to Claude together with the list of problems. This happens at most twice. After that the posts go to review anyway, and a person decides.

## 4. Review

The run now waits for you. An email arrives with the photo, the three drafts and two buttons: approve, or open the dashboard.

In the dashboard you can:

| Action                 | What it does                                                       |
| ---------------------- | ------------------------------------------------------------------ |
| **Edit**               | Change the text of any post, next to a preview                     |
| **Approve & Schedule** | Publish on Thursday at 17:00. You can still cancel or publish now  |
| **Approve & Publish**  | Publish right away                                                 |
| **Reject**             | Close the run without posting                                      |

> [!WARNING]
> Each post also has an **Included** tick for leaving a platform out. Do not rely on it yet: an unticked platform is still published. To keep a post from going out, reject the run.

The button in the email approves the posts as they are and schedules them for Thursday.

There are two roles, each with its own six-digit PIN. A **reviewer** can edit, approve and reject. An **admin** can also start, delete and retry runs.

## 5. Publish

Posts go to the Facebook Page, the Instagram business account and the LinkedIn company page, one after another. A problem with one does not stop the others.

| Result        | Meaning                                                      |
| ------------- | ------------------------------------------------------------ |
| **Completed** | Every post went out                                          |
| **Partial**   | Some went out. The rest can be retried                       |
| **Failed**    | None went out. Can be retried                                |

Before each post, the agent checks whether that platform already has one from this run. If so, it is skipped, so a retry does not post twice. A platform without credentials is skipped as well.

In **shadow mode** all of this runs, but the last call to the platform is not made.

## Looking after itself

- **Money.** Before each run it adds up the day's AI cost. At the limit, the run is refused and an email goes out.
- **Logins.** LinkedIn access can renew itself. An email warns you three days before something needs your attention.
- **Problems.** You get an email when a run fails, when only some posts went out, and when the Thursday deadline passes without an approval.
- **A daily summary.** One email with the day's runs so far and their cost.
- **Restarts.** Drafts and approvals are stored in the database, so you can still approve a run after the server restarts.

## Under the hood

```mermaid
stateDiagram-v2
    [*] --> discovering
    discovering --> generating
    generating --> validating
    validating --> regenerating
    regenerating --> validating
    validating --> awaiting_review
    awaiting_review --> scheduled
    scheduled --> awaiting_review
    awaiting_review --> publishing
    scheduled --> publishing
    awaiting_review --> rejected
    publishing --> completed
    publishing --> partial
    publishing --> failed
    partial --> completed
    failed --> partial
    failed --> completed
```

A run can also stop with `failed` at any step before publishing. The full list of allowed moves is in [`orchestrator.py`](../backend/agents/orchestrator.py).

| Folder                                          | What is inside                                              |
| ----------------------------------------------- | ----------------------------------------------------------- |
| [`backend/agents/`](../backend/agents)          | The agents, and the orchestrator that runs them in order     |
| [`backend/tools/`](../backend/tools)            | Claude, photos, storage, email and the social platforms      |
| [`backend/prompts/`](../backend/prompts)        | The writing instructions                                     |
| [`browser-worker/`](../browser-worker)          | The browser that reads listings, kept in its own container   |
| [`frontend/`](../frontend)                      | The dashboard                                                |
| [`supabase/migrations/`](../supabase/migrations) | The database schema                                         |
