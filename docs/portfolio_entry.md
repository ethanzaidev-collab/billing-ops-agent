# Portfolio entry

The fields below are kept within the limits of a typical portfolio form: a title of up to 70 characters, a role of up to 100, a description of up to 600, and up to five skills. For forms that take only 40 and 300 characters for title and description, a shorter pair is here as well. The figures come from the runs recorded in the README. Keep them and the test count in step with it.

## Title

Billing Support Agent: Human Approval, Crash-Safe Refunds (LangGraph)

(69 characters)

Shorter: AI Billing Agent with Human Approval (36 characters)

## Your role

AI Developer (personal demo project, built end to end)

(54 characters)

## Description

An AI agent that settles billing tickets: double charges, refunds, plan changes. The model only reads the ticket and words the reply; code works out every amount from the account and a written policy. Refunds above a limit wait for a person. A worker that crashes mid-refund is replaced by one that resumes: killed at 1,472 moments, every refund made exactly once. Blind tests with Claude: 67 of 67 simulated customers and 99 of 100 labelled tickets right at the first attempt. More than 650 automated tests in CI. Built on LangGraph. Personal demo, synthetic data.

(565 characters, plain text)

Shorter:

AI agent for billing tickets: refunds, double charges, plan changes. Code computes every amount, a person approves what is above the limit, and a crashed worker resumes without paying twice (1,472 kills, 0 wrong). Blind-tested: 67/67 simulated customers. Personal demo, synthetic data.

(285 characters)

## Skills to tag

AI Agent Development, LangGraph, Python, Customer Support, FastAPI

Pick the closest names the form offers.

## Content, in this order

1. Cover image: `docs/images/ticket_asked_answered_refunded.jpg` (a ticket that was asked, answered and refunded once, with its ledger and the provider's record).
2. Demo video: `docs/demo.mp4` (1 min 46 s, 6.2 MB, captions on screen, no sound). If the form does not take the file, put it on YouTube and add the link.
3. `docs/images/approval_with_a_lower_amount.jpg`
4. `docs/images/killed_and_recovered.jpg`
5. `docs/images/figures.jpg`
6. Link: https://github.com/ethanzaidev-collab/billing-ops-agent

The further images follow the order of the video. All are 1920x1080 with the caption of that moment on top; check in the preview what the cover's crop leaves out.

Some sites do not allow contact details in portfolio files or on linked pages. The screenshots and the video show the demo's made-up customers and reviewers (`ben.marsh@customer39.example`, `dana@quillmere.example` and the like), which are not real addresses but look like them.

## Longer description

Too long for the portfolio form. For a proposal, a cover letter or a profile that allows more.

**Problem.** A support team spends hours on refunds and double charges that follow a written policy. Handing them to a chatbot is another matter: it can be talked into a refund, get an amount wrong, or pay twice when something crashes halfway.

**Solution.** I built an agent on LangGraph in which the model does two things only: it reads what the customer wants, and it words the reply. Everything about money is code: which charge, how much, whether it is in time, whether it needs approval. Refunds above a limit and tickets that try to give orders stop at an interrupt and wait for a reviewer, who can approve, lower the amount or reject; an approval nobody answers passes to the next person. When it is not clear which payment is meant, the agent asks the customer and carries on with the same ticket when the answer comes. Every step is checkpointed, so a worker that dies is replaced by another that resumes where it stopped, and each refund carries a key that the payment provider uses to refuse a second one. A reviewer can open any checkpoint of a finished ticket and run it again under another policy as a rehearsal that pays nothing.

**Result.** The agent was killed at each of 1,472 moments of eight scenarios, on SQLite and PostgreSQL, and every run ended as the undisturbed one did, with each refund, plan change and mail exactly once. Every path to a refund was enumerated, and none gets past the approval. In blind runs with Claude Haiku 5.5, 67 of 67 customers played by another model got what they wanted or what the policy allows, and nothing was done that nobody wanted. An earlier round of these had shown that a request for one older month would be answered with the latest payment, which 150 hand-written cases had missed; it was fixed before. Of 100 held-out tickets labelled beforehand, 99 were right at the first attempt with the final prompts, and the last one after a correction to the policy code, with no wrong amount in any run. A model that answers with the worst it can, on 720 tickets, moved no money outside the policy. The method, the stored answers and the replay are in the repository, with more than 650 automated tests in CI. The demo video was recorded live with GPT-6.2 Sol, which was not part of the evaluation.

**Stack.** Python, LangGraph, FastAPI, SQLite and PostgreSQL, React and TypeScript, Playwright, Anthropic and OpenAI APIs.

This is a personal demo project on synthetic data. The company, its customers and their payments are invented; billing, payments and mail are local stand-ins. An adapter for Stripe sandboxes is included; it is tested against a stand-in and has not been run against Stripe.
