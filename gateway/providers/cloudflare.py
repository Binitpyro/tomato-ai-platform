"""What is different about Cloudflare Workers AI. Measured on 22 Dec 2026."""

from gateway.providers.openai_wire import OpenAIAdapter


class CloudflareAdapter(OpenAIAdapter):
    # It checks requests against a schema of its own for every model, and refuses some that all
    # others accept. So after a 400 another provider gets its chance: if the request is really
    # wrong, that one says so.
    provider_faults = ("AiError",)
    # GLM with both calls the tool again although it has the result: 15 of 15 times. Asked in
    # words, it gave the JSON 20 of 20 times, 6 of them inside a code block all the same.
    tools_or_format = True
