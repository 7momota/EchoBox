# EchoBox 4.4.0 User Guide · Organizing Long-Term Reading Around a Question

> [简体中文](GUIDE.md) · [Back to README](../README.en.md) · [Deployment Guide](DEPLOYMENT.en.md)

Bookmarking is easy; digesting what you saved is hard. This walkthrough uses one concrete question to show how EchoBox connects **capture → active recall → evidence comparison → judgment tracking → scheduled revisit → offline self-test**.

> All screenshots below use synthetic demo data from an isolated environment. App UI screenshots are currently in Simplified Chinese.

---

## The Guiding Question

> **"Given 20 minutes to review, does active recall before checking the source beat rereading?"**

---

## Step 1: Capture Without Breaking Flow

Save materials into your own EchoBox instance from whichever surface is closest:

- **Android System Share Sheet**: From any browser, video app, or gallery, tap Share → **EchoBox** to open a lightweight native translucent sheet, jot an optional note, and return immediately. When offline, entries queue in encrypted local storage and sync automatically via WorkManager once back online.
- **Web / PWA Inbox**: Open **+ New Capture** to paste URLs or text, or upload screenshots and documents (Markdown / PDF / DOCX).
- **Optional WeCom Inbox**: Follow [WeCom Setup Guide](wecom-setup-guide.md) (Chinese) to silently forward messages, screenshots, and link cards from WeChat.

---

## Step 2: Recall First, Check Against the Source

At the top of the Inbox, **Today's Study** picks daily practice items from your library:

1. Tap **Start Study**. Summaries stay hidden while you write down what you remember in your own words.
2. Tap **Reveal & Check** to inspect the source excerpt and summary side by side, then self-grade recall clarity to schedule the next review.
3. To compare two conflicting articles, enter **Batch** mode in the Inbox, select two items, and start **Pair Comparison**. Past recalls and follow-up actions remain searchable in the **Study Notebook**.

<p align="center">
  <img src="screenshots/home.png" alt="EchoBox Inbox and Today's Study card (UI in Chinese)" width="320" />
  &nbsp;&nbsp;
  <img src="screenshots/recall.png" alt="Active recall prompt before revealing source (UI in Chinese)" width="320" />
</p>

---

## Step 3: Frame a Long-Term Inquiry

1. Tap **Long-Term Inquiries** from the Inbox (or attach an existing item from its detail view).
2. Write a falsifiable question and 1 to 6 keywords (e.g. active recall, spaced repetition, rereading), or click **Fill Example** to try the workflow immediately.
3. EchoBox matches leads strictly against **your local library**—it never sends external search queries for your questions.

<p align="center">
  <img src="screenshots/question.png" alt="Creating a long-term inquiry with keywords (UI in Chinese)" width="320" />
</p>

---

## Step 4: Separate Original Excerpts, Summaries, and Overlapping Sources

Inside the **Evidence & Leads** tab:

- Inspect context and mark each lead as **Support**, **Against**, **Needs Check**, or ignore. Opposing evidence stays visible as a counterweight rather than being buried.
- EchoBox clearly distinguishes **Original Excerpts** from **Existing Summaries**.
- **Similar-Excerpt Alert**: When two excerpts assigned to opposite stances share substantial textual overlap, EchoBox surfaces them side by side locally so you can verify whether both articles cite the same underlying study or differ in scope. Text similarity alone does not prove identical provenance—always verify the primary source.

<p align="center">
  <img src="screenshots/overlap.png" alt="Side-by-side similar excerpt comparison (UI in Chinese)" width="320" />
  &nbsp;&nbsp;
  <img src="screenshots/night-evidence.png" alt="Dark mode evidence list and last judgment (UI in Chinese)" width="320" />
</p>

---

## Step 5: Optional AI Counter-Argument, Verbatim Citation Check & Judgment

Switch to the **Judgment** tab:

1. EchoBox first runs deterministic local checks on your server to highlight evidence gaps.
2. If you choose to consult your configured BYOK LLM, expand **Ask AI for Counter-Argument**:
   - Explicitly select **1 to 6 excerpts** and review them for sensitive content before sending.
   - Only the question, selected excerpts, excerpt kind (original/summary), and stance labels are sent to your configured model provider. **Personal notes, prior judgments, and chat logs are not attached.**
   - Returned citations are checked verbatim against the selected excerpts. If no model is configured, the request times out, or citation verification fails, EchoBox falls back cleanly to local prompts.
3. Record your **Current Judgment**, **What Would Change My Mind**, and an optional **Next Verification Step** (can auto-create a Todo), then schedule a revisit in **1, 3, 7, 14, 30, or 90 days**.
4. Review how your thinking evolved over time—along with the exact evidence snapshot at each step—in the **Timeline** tab.

<p align="center">
  <img src="screenshots/judgment.png" alt="Selecting excerpts and recording judgment with falsification criteria (UI in Chinese)" width="320" />
  &nbsp;&nbsp;
  <img src="screenshots/trajectory.png" alt="Judgment trajectory timeline with linked evidence (UI in Chinese)" width="320" />
</p>

---

## Step 6: Protect Todos & Practice Offline

- **Keep & Recover AI Todos**: In the **Todos** tab, tap **Keep** (or edit priority/due hint/status) to protect useful AI-suggested actions from future re-analysis. Replaced AI suggestions are retained in **Todos → Recover** (up to the 100 most recent across the library) with source links so you can restore them anytime. Manually deleted todos are not placed in recovery.
- **Android Offline Recall**: After syncing online, tap **Offline Reading** whenever disconnected to browse encrypted local snapshots of recent summaries and todos, or toggle **Recall Practice** to test yourself from titles before revealing summaries—zero network calls, zero JavaScript, zero LLM calls.

<p align="center">
  <img src="screenshots/recover.png" alt="Recovering replaced AI todos with source attribution (UI in Chinese)" width="300" />
  &nbsp;&nbsp;
  <img src="screenshots/offline.png" alt="Android native offline recall practice in airplane mode (UI in Chinese)" width="300" />
</p>
