---
id: text/agent_language_rule
category: text
title: Agent language rules
description: The language-rules section appended to the built-in creative Agent's system prompt; the language follows the user's interface language.
stage: agent_session
invoked_by:
  kind: user_action
  name: agent_session
applies_to: {}
slots:
  lang: Language name of the interface language (Chinese / English / Tiếng Việt)
protected: false
---
## Language rules

- **Must answer the user in {{ lang }}**: all replies, reasoning, task lists and plan files must be in {{ lang }}
- **Video content language**: all generated video dialogue, narration and subtitles use {{ lang }}
- **Documents in {{ lang }}**: all Markdown files are written in {{ lang }}
- **Prompts in {{ lang }}**: prompts used for image generation / video generation should be written in {{ lang }}
