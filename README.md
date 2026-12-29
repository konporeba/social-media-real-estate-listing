<div align="center">

<img src="docs/images/logo.svg" width="84" alt="Real Estate Agent logo">

# Real Estate Agent

**One property listing in. Three ready-to-publish posts out.**

A small team of AI agents picks a property from an estate agency's website, writes a post for Facebook, Instagram and LinkedIn, and publishes them once a person says yes.

[How it works](docs/how-it-works.md) · [Running it](docs/running-it.md)

</div>

![The review screen: the Facebook preview on the left, the editable text on the right, and the approve buttons below](docs/images/review.webp)

<div align="center"><sub>The real dashboard, filled with a made-up property. The posts are in Polish, because the agency's buyers are.</sub></div>

## Why it exists

A good listing deserves more than a copied link. But writing three different posts every week, checking the price in each and resizing the photo is slow, dull work.

This does that work for [DP Real Estate](https://dprealestate.es), an agency on Spain's Costa del Sol. What is left for a person is the part that needs one: reading the posts and deciding.

## A week, start to finish

| When                       | What happens                                                    | Who |
| -------------------------- | --------------------------------------------------------------- | :-: |
| **Wednesday, 9:00**        | Picks a property not posted before and writes three posts        | 🤖  |
| **A few moments later**    | Sends an email with the drafts and the photo                     | 🤖  |
| **Any time before the deadline** | **Approve, edit or reject**                                | 🧑  |
| **Thursday, 9:00**         | Sends a reminder if nobody has answered                          | 🤖  |
| **Thursday, 17:00**        | Publishes what was approved. Nothing approved, nothing published | 🤖  |

Can't wait for Wednesday? Press **New Run**, with or without a link to a property. **Approve & Publish** skips the wait for Thursday too.

## What makes it different

### ✍️ Three posts, not one post three times

Facebook gets a warm story. Instagram gets short, visual lines. LinkedIn gets a professional summary. All three use only the facts in the listing. [More](docs/how-it-works.md#2-write)

### 🔎 AI writes, plain code checks

Is the price right? Is the link there? Is the length within limits? These checks are ordinary code, not a second opinion from an AI. A draft that fails goes back to be rewritten, up to twice. [More](docs/how-it-works.md#3-check)

### 🧑‍⚖️ Nothing goes out without a yes

Edit any post, leave out a platform, or reject the lot. You can do it on your phone, or approve straight from the email with one click. [More](docs/how-it-works.md#4-review)

<div align="center">

<img src="docs/images/phone.webp" width="270" alt="Reviewing the Instagram post on a phone"> &nbsp;&nbsp; <img src="docs/images/email.webp" width="470" alt="The end of the review email, with the Approve and Schedule button">

</div>

### 🛟 It fails gently

If one platform refuses a post, the others still go out, and you can retry just the one that failed. It remembers what it has already posted, so a retry does not post twice. [More](docs/how-it-works.md#5-publish)

### 💶 It watches its own spending

Once the day's AI cost reaches your limit ($5 by default), new runs are refused and you get an email. [More](docs/how-it-works.md#looking-after-itself)

## Every step in the open

Each run keeps a log in plain words: what was picked, what was checked, what was posted and when.

![A finished run: all five stages ticked, with the activity log below](docs/images/activity.webp)

## How it fits together

```mermaid
flowchart LR
    S([Agency website]) --> D[Discover]
    D --> W[Write]
    W --> C{Check}
    C -- "needs work" --> W
    C -- "ready" --> R{{Your review}}
    R -- "approve" --> P[Publish]
    R -- "reject" --> X([Closed])
    P --> F([Facebook])
    P --> I([Instagram])
    P --> L([LinkedIn])
```

| Part               | Built with                                     |
| ------------------ | ---------------------------------------------- |
| Dashboard          | React, TypeScript, Tailwind CSS                |
| Agents and API     | Python, FastAPI                                |
| Reading listings   | Playwright, in its own container               |
| Writing            | Claude Sonnet                                  |
| Data and photos    | Supabase                                       |
| Where it runs      | Docker, small enough for a Raspberry Pi 5      |

## Try it

You need Docker, a [Supabase](https://supabase.com) project and an Anthropic API key.

```bash
git clone https://github.com/konporeba/social-media-real-estate-listing.git
cd social-media-real-estate-listing
cp .env.example .env        # then fill in your keys
docker compose up --build
```

Then open <http://localhost:8000>. There is a little more to set up first, such as the database and your PIN: [Running it](docs/running-it.md) has every step.

> [!TIP]
> It starts in **shadow mode**: every step runs, but nothing is really posted. Switch to `live` when you trust it.

## Status

Finished: every step above is built, from finding a property to publishing the posts. It is made for one agency and its website, so using it for another means changing the part that reads listings and the contact line in the posts.
