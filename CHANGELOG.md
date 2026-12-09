# Changelog

## 1.1.0

- Report window: a filter on every column (value list with search, like a spreadsheet), a sort, and "Download filtered report".
- A clear message, and no half answer, when the AI service is down.
- "Show the site name" now keeps the same report and only swaps the IDs for names.
- A different report no longer keeps the filters, date or grouping of the one before it.
- Filters typed in plain words ("qualified no", "lead source Google", "received quotes") are remembered for the next change.
- "remove the segment grouping" removes it.
- A call outcome and a quote status are no longer counted from the partner's contact status.
- "qualified yes or no" is shown as two columns, and Edit report keeps them.
- Checked with 150 generated conversations (single questions, typed changes, Edit report changes) and 30 report switches:
  correct answers went from about 60% to about 93% of steps.

## 1.0.0

First public version. Developed privately, then published with invented sample data.

- Plain-English questions turned into one checked, read-only SQL query.
- Schema retrieval with vector search, keyword search and re-ranking.
- Follow-up questions that change the same report.
- Voice input with Whisper.
- Chat history, saved preferences and sharing.
- Light, dark and system themes.
- Scheduled reports that run on the ERP and arrive by email.
- Unit tests that need no ERP or AI service.
