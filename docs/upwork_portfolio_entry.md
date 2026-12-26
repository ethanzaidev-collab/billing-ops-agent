# Upwork portfolio entry

The fields below fit the limits in Upwork's support article on adding a portfolio project, as read on 26 December 2026: a title of up to 70 characters, a role of up to 100, a description of up to 600, and up to five skills. Another Upwork page is reported to give 40 and 300 for title and description, so a shorter pair is here as well, in case the form insists. The figures come from the runs recorded in the README. Keep them and the test count in step with it.

## Title

Billing Support Agent: Human Approval, Crash-Safe Refunds (LangGraph)

(69 characters)

Shorter: AI Billing Agent with Human Approval (36 characters)

## Your role

AI Developer (personal demo project, built end to end)

(54 characters)

## Description

An AI agent that settles billing tickets: double charges, refunds, plan changes. The model only reads the ticket and words the reply; code works out every amount from the account and a written policy. Refunds above a limit wait for a person, who can approve, lower or reject. If a worker crashes mid-refund, another resumes from the last checkpoint and nothing is paid twice: killed at 1,472 moments, every refund made exactly once. Blind tests with Claude: 100 of 100 held-out tickets ended right. 530 automated tests in CI. Built on LangGraph. Personal demo, synthetic data.

(576 characters, plain text)

Shorter:

AI agent for billing tickets: refunds, double charges, plan changes. Code computes every amount, a person approves what is above the limit, and a crashed worker resumes without paying twice (killed at 1,472 moments, 0 wrong). Blind-tested: 100/100 held-out tickets. Personal demo, synthetic data.

(296 characters)

## Skills to tag

AI Agent Development, LangChain, Python, Customer Support, FastAPI

Pick the closest names the form offers. LangGraph may not be on its list; LangChain is the nearest.

## Content, in this order

1. Cover image: `docs/images/ticket_asked_answered_refunded.jpg` (a ticket that was asked, answered and refunded once, with its ledger and the provider's record).
2. Demo video: `docs/demo.mp4` (1 min 47 s, 7.8 MB, captions on screen, no sound). If the form does not take the file, put it on YouTube and add the link.
3. `docs/images/approval_with_a_lower_amount.jpg`
4. `docs/images/killed_and_recovered.jpg`
5. `docs/images/figures.jpg`
6. Link: https://github.com/ethanzaidev-collab/billing-ops-agent

The further images follow the order of the video. All are 1920x1080 with the caption of that moment on top; check in the preview what the cover's crop leaves out.

Upwork does not allow contact details in portfolio files or on linked sites. The screenshots and the video show the demo's made-up customers and reviewers (`ben.marsh@customer39.example`, `dana@quillmere.example` and the like), which are not real addresses but look like them.

## Longer description

Too long for the portfolio form. For a proposal, a cover letter or a profile that allows more.

**Problem.** A support team spends hours on refunds and double charges that follow a written policy. Handing them to a chatbot is another matter: it can be talked into a refund, get an amount wrong, or pay twice when something crashes halfway.

**Solution.** I built an agent on LangGraph in which the model does two things only: it reads what the customer wants, and it words the reply. Everything about money is code: which charge, how much, whether it is in time, whether it needs approval. Refunds above a limit and tickets that try to give orders stop at an interrupt and wait for a reviewer, who can approve, lower the amount or reject; an approval nobody answers passes to the next person. When it is not clear which payment is meant, the agent asks the customer and carries on with the same ticket when the answer comes. Every step is checkpointed, so a worker that dies is replaced by another that resumes where it stopped, and each refund carries a key that the payment provider uses to refuse a second one. A reviewer can open any checkpoint of a finished ticket and run it again under another policy as a rehearsal that pays nothing.

**Result.** The agent was killed at each of 1,472 moments of eight scenarios, on SQLite and PostgreSQL, and every run ended as the undisturbed one did, with each refund, plan change and mail exactly once. Every path to a refund was enumerated, and none gets past the approval. In blind runs with Claude Haiku 5.5, on tickets labelled before the model saw them, 80 of 80 held-out tickets and 20 of 20 held-out conversations ended as labelled, with no wrong amount and nothing paid that should not have been; four independent readings of the held-out tickets agreed on all 80. A model that answers with the worst it can, on 720 tickets, moved no money outside the policy. The method, the stored answers and the replay are in the repository, with 530 automated tests in CI. The demo video was recorded live with GPT-6.2 Sol, which was not part of the evaluation.

**Stack.** Python, LangGraph, FastAPI, SQLite and PostgreSQL, React and TypeScript, Playwright, Anthropic and OpenAI APIs.

This is a personal demo project on synthetic data. The company, its customers and their payments are invented; billing, payments and mail are local stand-ins, and no real payment provider was connected.
