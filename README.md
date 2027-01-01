# openSource

An animated AI chat for the Termux terminal, with a pixel mascot named Pip. One Python file, no pip packages.

## Run

    pkg install python
    python openSource.py

## Features

- Free chat models that need no key, with automatic switching when one is slow or down
- Import text and code files (menu, or `/import path`)
- Touch menu, chat history, copy buttons, screen size settings
- Runs code blocks only after you approve each one
- `/share` uploads a chat as a secret GitHub gist (anyone with the link can read it)

## Models

| Service | Key | Notes |
|---|---|---|
| Kilo (default) | none | hourly limit per IP |
| OVHcloud | none | very low rate limit, short replies |
| LLM7 | none | may stop at any time |
| Ollama | none | runs on your phone, install separately |
| Gemini, OpenRouter | free key | optional |

These services belong to other companies. Their limits can change, and they may log what you send. Don't send private data. Run `/test` to see which ones work right now.

Type `/help` in the app for all commands.
