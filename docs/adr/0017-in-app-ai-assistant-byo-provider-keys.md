# ADR 0017: In-app AI assistant on the user's own provider keys

Status: accepted (planned; not yet implemented in this release)

Amends [ADR 0015](0015-local-snapshot-diff-proofreading-byo-agent.md) (reverses its rejected
in-app AI client option) and extends [ADR 0007](0007-optional-paid-processing.md).

Running an AI-assisted paper from ideation to submission currently means juggling an external
agent host, Agent CLI flags, transcript imports, and the web interface. That is too much
machinery for daily coursework and impossible to hand to a non-technical user. The Reading
Room will therefore become an AI client itself: a planned in-app assistant calls the provider
with the user's own API key, and its only tools are the Reading Room's own service calls—the
same checks the Agent CLI passes through. Because the model has no shell or file access, the
policy and source-permission checks are stronger in the app than in the Agent CLI, and every
turn can be captured natively in the project work record.

## Decision

Planned for future releases (not yet implemented in this release):

- **Provider parity.** Claude, Gemini, and OpenAI keys are interchangeable for everything the
  assistant does: chat, tool calls into Reading Room checks, and structured proposals. Only
  capabilities all three support well are used; provider-only features (hosted file search,
  provider web search, computer use, grounding) stay off by default. Each provider gets a thin
  in-house adapter behind one interface rather than a large abstraction library.
- **Two levels, not model names.** Users choose a provider and a default level—**Everyday**
  (fast, inexpensive) or **Careful** (the provider's strongest reasoning model)—and can switch
  per chat or task. Proofreading defaults to Careful. A curated, versioned model list ships
  with the Reading Room, recording each model's identifier, prices, price-check date, and
  confirmed tool support; refreshing it is a release task. A retired or unreachable model is
  reported plainly, never silently substituted. An advanced, hidden-by-default custom model
  identifier requires a user-entered price or accepts a conservative per-request hold. Every
  assistant turn records provider, model, and level.
- **Keys and consent.** Keys live in the macOS Keychain, one per provider, are shown only by
  their last four characters, and never enter logs, records, or exports. The existing
  environment-variable path remains a power-user fallback. As in ADR 0007, a saved key makes
  the assistant ready, not allowed: enabling it is a separate explicit opt-in.
- **A separate assistant budget.** Chat and proofreading share a monthly assistant budget kept
  apart from the semantic and review budget, with a suggested $10 that the user accepts or
  edits. Each request reserves conservatively from its input estimate, curated prices, and
  maximum response length (or, for a custom model, the user-entered price or a conservative
  flat hold). When prices are known and the request finishes cleanly, the reservation settles
  to actual cost; for an unpriced custom model using a flat hold, the conservative hold is
  retained as an explicitly labeled estimate, and on an uncertain timeout the reservation is
  retained as an uncertain cost (as in [ADR 0007](0007-optional-paid-processing.md)). Each
  question has a tool-step cap (for example, eight) and asks
  before continuing. A plain-language meter announces 80% and 100%; at the limit the chat
  pauses and offers a recorded, never-automatic limit increase. Switching to Careful states
  its relative cost.
- **Spending never rides on a GET.** Every request that can spend money is a state-changing
  request protected by the existing Host, Origin, and CSRF checks.
- **Provider data use is disclosed, not detected.** Setup warns that some free API tiers may
  use requests for training and links each provider's data-use terms.
- **The Agent CLI remains the power-user lane**, unchanged, for Antigravity, Codex, and Claude
  Code.

## Considered options

- **Local models only (Ollama, LM Studio, MLX):** deferred. They would allow full use of
  restricted sources at no cost, but multi-gigabyte downloads, memory limits, weaker research
  quality, and hard onboarding make them a poor default. The adapter's OpenAI-compatible
  shape lets them arrive later through the custom-model setting.
- **Driving the user's existing agent host as a subprocess (`codex exec`, `claude -p`):**
  rejected. It would reuse subscriptions, but non-technical users will not have those hosts,
  the hosts' shell access makes the checks advisory again, and their transcript formats are
  brittle.
- **A raw model picker or automatic routing by task:** rejected as jargon-heavy, unpriced, and
  hard to disclose honestly.
- **No in-app AI (status quo):** rejected because it leaves the juggling problem in place.

## Consequences

- API billing is separate from consumer chat subscriptions, which the setup screen must
  explain in plain language.
- The curated model list becomes release-maintained data with its own price verification.
- Restricted-source handling, chat records, and activity policy for this assistant are
  governed by [ADR 0018](0018-local-only-text-never-sent-by-reading-room.md) and
  [ADR 0019](0019-native-assistant-chats-in-work-records.md).
