FROM nousresearch/hermes-agent:v0.23.4
ENV TELEGRAM_WEBHOOK_PORT=10000
ENV HERMES_TIMEZONE=Africa/Cairo
ENV HERMES_GATEWAY_NO_SUPERVISE=1
CMD ["sh","-c","hermes config set skills.write_approval true && hermes config set memory.write_approval true && hermes config set model.provider gemini && hermes config set model.default gemini-3.8-flash && exec hermes gateway run --no-supervise"]
