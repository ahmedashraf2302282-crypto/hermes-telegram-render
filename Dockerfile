FROM nousresearch/hermes-agent:v0.23.4
ENV TELEGRAM_WEBHOOK_PORT=10000
ENV HERMES_TIMEZONE=Africa/Cairo
ENV HERMES_GATEWAY_NO_SUPERVISE=1
CMD ["sh", "-c", "sed -i '/^fallback_providers:/,${/^fallback_providers:/d;/^[ -]/d}' /opt/data/config.yaml ; hermes config set skills.write_approval true && hermes config set memory.write_approval true && hermes config set model.provider gemini && hermes config set model.default gemini-3.5-flash-lite && hermes config set stt.enabled true && hermes config set stt.provider groq && hermes config set stt.language '' && hermes config set tts.provider edge && hermes config set tts.edge.voice ar-EG-ShakirNeural ; printf '\\nfallback_providers:\\n  - provider: gemini\\n    model: gemini-3.1-flash-lite\\n  - provider: gemini\\n    model: gemini-3.6-flash\\n  - provider: custom\\n    model: openai/gpt-oss-120b\\n    base_url: https://api.groq.com/openai/v1\\n    key_env: GROQ_API_KEY\\n' >> /opt/data/config.yaml ; exec hermes gateway run --no-supervise"]
