# How CartMind works

This guide explains the logic behind CartMind: what happens to a request, how products are scored, where the safety rules live, and how to extend the agent.
For setup, configuration, the API reference and the architecture diagrams, see the [README](../README.md).

It describes the default `agent` mode unless it says otherwise.

1. [One request, start to finish](#1-one-request-start-to-finish)
2. [How products are filtered](#2-how-products-are-filtered)
3. [How scoring works](#3-how-scoring-works)
4. [How the safety rules work](#4-how-the-safety-rules-work)
5. [Pausing, resuming and restarts](#5-pausing-resuming-and-restarts)
6. [What happens when a model call fails](#6-what-happens-when-a-model-call-fails)
7. [Chatting during a session](#7-chatting-during-a-session)
8. [Extending CartMind](#8-extending-cartmind)
9. [Known gaps](#9-known-gaps)

---

## 1. One request, start to finish

The request is: *"a laptop under ₹50k for coding, 16GB RAM"*. The four laptops below are made up, but the filter results and scores come from running the project's own code on them.

```mermaid
flowchart LR
    A["Understand"] --> B["Research"] --> C["Filter"] --> D["Score"] --> E{{"You approve"}}
    E -- yes --> F["Add to cart"] --> G["Verify cart"]
    E -- no --> H(["Nothing added"])
```

### Step 1: Understand

The model turns the sentence into structured requirements ([requirements.py](../backend/app/agents/requirements.py)):

```json
{
  "category": "laptop",
  "budget": { "maximum": 50000, "currency": "INR" },
  "use_case": "coding",
  "requirements": { "ram": "16GB+" },
  "preferences": [],
  "priorities": []
}
```

`requirements` are mandatory and can remove a product. `priorities` only change the scoring weights. `preferences` are passed to the browsing agent as nice-to-haves.

If the category is empty, the session stops at `needs_clarification` and asks what you want to buy.

### Step 2: Research

The browser opens on Amazon.in results for `laptop 16GB RAM`, with a price filter of ₹50,000. From there the model reads the page and picks one action at a time until it has 5 candidates or has used 12 steps. Both limits are configurable.

Suppose it reports these:

| | Price | Processor | RAM | Rating | Reviews |
|---|---:|---|---|---:|---:|
| Laptop A | ₹47,990 | Ryzen 5 | 16GB | 4.2 | 3,100 |
| Laptop B | ₹42,990 | Core i3 | 16GB | 4.1 | 850 |
| Laptop C | ₹45,990 | Core i5 | 8GB | 4.4 | 5,200 |
| Laptop D | ₹44,990 | Core i5 | *not stated* | 4.6 | 6 |

All four have a 512GB SSD and a Full HD display.

### Step 3: Filter

- **C is removed**: `ram 8 < 16`.
- **D stays, with two warnings**: `ram not stated in the listing` and `only 6 reviews`.

### Step 4: Score and recommend

| | Performance | Display | Rating | Value | Confidence | Penalty | **Score** |
|---|---:|---:|---:|---:|---:|---:|---:|
| Laptop A | 79 | 70 | 84 | 42 | 87 | 0 | **72.1** |
| Laptop B | 68 | 70 | 82 | 48 | 73 | 0 | **68.1** |
| Laptop D | 64 | 70 | 81 | 46 | 21 | −16 | **44.5** |

Laptop A wins. The model then writes the explanation, but it does not choose the winner: the ranking is plain Python.

### Step 5: Ask

The status becomes `waiting_for_approval` and the graph pauses. You can approve A, pick another shortlisted laptop, cancel, or keep chatting.

### Step 6: Act and verify

After approval, CartMind opens the product page, checks the price and stock, clicks **Add to Cart**, then opens the cart and looks for the item. Only then does the session become `completed`.

On Amazon.in a scripted routine does this with no model calls. If it can't finish, the browsing agent takes over.

---

## 2. How products are filtered

The rules are in [research.py](../backend/app/agents/research.py).

| Situation | Result |
|---|---|
| Price above the budget | Removed |
| A stated spec falls short of a mandatory one | Removed |
| Marked unavailable | Removed |
| Mandatory RAM, storage, ANC, camera or battery capacity (mAh) not stated | Kept with a warning |
| No reviews, or fewer than 10 | Kept with a warning |
| At least 10 reviews but rated below 3.5 | Kept with a warning |

Listings often leave specs out of the title, so a missing spec is treated as unknown rather than as a failure. Other unstated specs, such as battery hours, pass without a warning.

If nothing survives, CartMind shows up to three near-misses: available products that fail exactly one requirement.

---

## 3. How scoring works

The code is in [comparison.py](../backend/app/agents/comparison.py). Each product gets a score from 0 to 1 per criterion. The final score is the weighted average × 100, minus any warning penalty.

### Weights

Each product family has its own weights. For example:

| Family | Weights before normalising |
|---|---|
| Laptop | performance 0.25, rating 0.25, battery 0.20, value 0.20, display 0.10, confidence 0.10 |
| Headphones | rating 0.35, battery 0.25, value 0.25, features 0.15, confidence 0.10 |
| Book | rating 0.50, confidence 0.30, value 0.20 |
| Anything else | rating 0.40, value 0.40, confidence 0.20 |

Phones, tablets, watches, TVs, cameras and appliances have their own rows in `BASE_WEIGHTS`.

Two adjustments happen before the weights are normalised to add up to 1:

- **Your priorities count 2.5 times as much.** "Battery is most important" multiplies the battery weight by 2.5.
- **Missing data doesn't remove a criterion.** A criterion counts if at least half the products have data for it, or if you prioritised it and any product does. A product with no data scores 0.4 on it, and the recommendation says so. In the example no listing stated battery life, so battery was left out and the other weights grew.

### Criteria

| Criterion | How it is calculated |
|---|---|
| Rating | Average adjusted for the number of reviews (see below), divided by 5. Unrated products get 0.4. |
| Confidence | Grows with the logarithm of the review count: about 0.25 at 10 reviews, 0.75 at 1,000 and 1.0 at 10,000 or more. |
| Value | `1 − 0.6 × price ÷ budget`. With no budget, the most expensive candidate's price is used. |
| Performance | Laptops: processor, RAM, storage and a small bonus for an NVIDIA GPU. Phones and tablets: RAM and storage. |
| Battery | Hours relative to the best candidate, or mAh ÷ 6,000. |
| Display, camera, features | Simple rules based on the specs and title. |

### Why 4.4★ can beat 4.7★

A 4.7 average from 12 reviews is weak evidence. CartMind therefore adds 100 imaginary 4.0★ reviews to every product before averaging:

```text
adjusted = (rating × reviews + 4.0 × 100) ÷ (reviews + 100)

4.7★ from 12 reviews    → (56.4 + 400) ÷ 112      = 4.08
4.4★ from 8,000 reviews → (35,200 + 400) ÷ 8,100  = 4.40
```

With few reviews the result stays close to 4.0. With thousands, the real rating dominates.

### Warnings and ties

Each warning costs 8 points, up to 30. Equal scores are settled by review count, then by lower price.

---

## 4. How the safety rules work

The model proposes actions, and code decides whether to run them. The prompt also tells the model not to buy anything, but the protection does not depend on the model obeying. The checks are in [browser_agent.py](../backend/app/tools/browser_agent.py):

| Check | What it stops |
|---|---|
| `check_url` | Opening sites outside `AGENT_ALLOWED_DOMAINS`, and checkout or payment URLs |
| `check_click` | Pressing anything labelled or named Buy Now, Checkout, Place Order, Pay Now and similar, or links that lead to checkout |
| `_guard_key` | Doing the same with the keyboard: Enter and Space get the same checks as a click, including when Enter would submit a form |
| `check_type` | Typing into password, card, CVV, OTP, PIN or UPI fields, or into any field on a sign-in page |
| Price gate in `_guard_press` | Pressing Add to Cart before `confirm_price` has been called |
| `_post_navigation_guard` | Staying on a disallowed page after a click, key press or form submit: the browser goes back |
| `_in_cart` | Trusting the model's claim of success: the cart is reopened and searched for the item |

When a check refuses an action, the reason goes back to the model as feedback so it can try something else.

If the displayed price differs from the approved one by more than ₹0.50, the run stops and asks you again.

**Approval is strict.** The graph continues only if it receives exactly `approved: true`; anything else is a refusal ([approval.py](../backend/app/agents/approval.py)). Typing "add it to cart" in chat only points you to the button. The API also changes the session from waiting to `executing` in a single database update, so two simultaneous clicks cannot both start the action.

**Robot checks are never solved.** On a search engine, the agent is told to go elsewhere. On a shop, it pauses and asks you.

---

## 5. Pausing, resuming and restarts

CartMind pauses in two different ways, and they behave differently if the server restarts.

| | Approval or price change | Sign-in or robot check |
|---|---|---|
| Status | `waiting_for_approval`, `price_changed` | `waiting_for_user` |
| Mechanism | LangGraph `interrupt()` | A worker thread waits in [handoff.py](../backend/app/services/handoff.py) |
| Where the pause is stored | SQLite checkpoint | Server memory, with the browser open |
| Time limit | None | `USER_ACTION_TIMEOUT`, 15 minutes by default |
| After a restart | **Still works** | **Marked failed**; start the search again |

A sign-in pause can't survive because the open browser and the waiting thread are both gone. At startup, `fail_interrupted()` in [sessions.py](../backend/app/services/sessions.py) marks sessions that were searching, adding to cart or waiting for you as failed, so none of them look active forever.

If the restart happened while an item was being added, check your cart: the click may already have gone through.

**One browser at a time.** All sessions share one Chrome profile, and Chrome can't open the same profile twice. A second session waits until the first closes the browser, including while the first is waiting for you to sign in.

### Cancelling

Cancel works at any point ([cancellation.py](../backend/app/services/cancellation.py)):

```mermaid
flowchart TD
    C["Cancel"] --> P{"Is the session<br/>paused?"}
    P -- yes --> R["End the pause as a refusal"]
    P -- no --> K{"Add to Cart<br/>being pressed?"}
    K -- no --> S["Mark cancelled<br/>run can no longer save or add"]
    K -- yes --> T["Too late: check the cart<br/>and report what happened"]
```

- **Paused:** the pause ends as a refusal.
- **Searching, or before Add to Cart is pressed:** the session shows as cancelled at once, and the run can no longer save results or add anything. The browser closes when the current step ends, which can take a while if a model call is in progress.
- **Add to Cart already pressed:** the click can't be undone. CartMind says it is too late, checks the cart and reports what happened. If the attempt failed, it stops there and asks you to check your cart.

---

## 6. What happens when a model call fails

[gemini.py](../backend/app/llm/gemini.py) tries these in order:

1. The main Gemini model with each of your keys.
2. Each fallback Gemini model with each key.
3. Groq, if configured.
4. A wait of up to 90 seconds in total, if something will recover in that time.

A key and model that hit a per-minute limit are skipped for 70 seconds; a daily limit skips them for 6 hours.

If everything fails, each step has its own fallback:

| Step | Without a model |
|---|---|
| Understanding the request | Pattern-matching rules |
| Research | Scripted Amazon.in search |
| Scoring | Not affected; it never uses a model |
| Comparison and recommendation text | Templates |
| Adding to cart | The scripted Amazon.in routine works; other shops fail with a message |
| Chat | Simple rules and the built-in buying guides |

---

## 7. Chatting during a session

Each message is classified as one of four intents ([chat_service.py](../backend/app/services/chat_service.py)):

| Intent | Example | Effect |
|---|---|---|
| Question | "why this one?" | Answered from the shortlist, the recommendation and the buying guides |
| Refine | "raise the budget to 60k" | Merged into the requirements, then a new search starts |
| Approve | "add it to cart" | Asks you to use the button; nothing is added |
| Cancel | "never mind" | Cancels the session while it is paused; use the Cancel button while the agent is working |

While the agent is searching or adding to cart, it replies that it is busy.

The buying guides are the Markdown files in [knowledge_base/documents](../knowledge_base/documents). They are searched by keyword relevance (TF-IDF), so no embedding service is needed.

---

## 8. Extending CartMind

### Add a buying guide

Add a `.md` file to `knowledge_base/documents/` and restart the backend. Each `## ` section is indexed separately, and text before the first `## ` heading is ignored.

### Add a product category

Any product already works with the generic weights. To score a category properly:

1. In [comparison.py](../backend/app/agents/comparison.py), add its keywords to `FAMILY_WORDS` and its weights to `BASE_WEIGHTS`.
2. If it needs its own criteria, calculate them in `criteria_scores`. A weight with no matching score is ignored.
3. If it has new specs, extract them in `parse_title_specs` in [amazon_tool.py](../backend/app/tools/amazon_tool.py), and add alternative names to `SPEC_ALIASES` in [requirements.py](../backend/app/agents/requirements.py).
4. Add a case to `tests/test_agents/test_scoring.py`.

### Add a shop

1. Add its domain to `AGENT_ALLOWED_DOMAINS`.
2. Add its cart page to `CART_URLS` in [browser_agent.py](../backend/app/tools/browser_agent.py). Without this, CartMind can't verify the cart and reports a failure.
3. **Check its checkout.** Make sure its button labels and URLs match `BLOCKED_LABEL` and `BLOCKED_URL`, and extend them if not. Do this before any real run.
4. Update the instructions in `research_with_agent`. By default research starts on Amazon.in, so the agent won't visit the new shop unless told to.
5. Add its sign-in page to `SITES` in [login.py](../backend/login.py).

### Add a browser tool

In [browser_agent.py](../backend/app/tools/browser_agent.py):

1. Define a Pydantic class. Its docstring and fields are what the model sees.
2. Add it to `COMMON_TOOLS`, `RESEARCH_TOOLS` or `SHOPPING_TOOLS`.
3. Handle it in `_execute`, and add its activity text to `_describe`.
4. If it can click, type or navigate, run the matching checks from [section 4](#4-how-the-safety-rules-work): `_guard_press`, `_guard_key`, `check_type` or `check_url`. They raise `Refused` when an action isn't allowed.
5. Add a guardrail test to `tests/test_agents/test_browser_agent.py`.

---

## 9. Known gaps

- **Button checks rely on names.** A purchase button with no recognisable text, name or link would pass the label check. The checkout page it opens is still blocked by its URL.
- **No review text for live products.** Only the rating and review count are used.
- **Specs come from listing text.** If a listing is wrong or incomplete, so is the score.
