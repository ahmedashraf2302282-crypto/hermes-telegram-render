FROM nousresearch/hermes-agent:v0.23.4
ENV TELEGRAM_WEBHOOK_PORT=10000
ENV HERMES_TIMEZONE=Africa/Cairo
ENV HERMES_GATEWAY_NO_SUPERVISE=1
CMD ["sh", "-c", "hermes config set skills.write_approval true && hermes config set memory.write_approval true && hermes config set model.provider gemini && hermes config set model.default gemini-3.5-flash-lite && hermes config set stt.enabled true && hermes config set stt.provider groq && hermes config set stt.language '' && hermes config set tts.provider edge && hermes config set tts.edge.voice ar-EG-ShakirNeural && (python3 -c \"import yaml;p='/opt/data/config.yaml';d=yaml.safe_load(open(p)) or {};d['fallback_providers']=[{'provider':'gemini','model':'gemini-3.1-flash-lite'},{'provider':'gemini','model':'gemini-3.6-flash'}];yaml.safe_dump(d,open(p,'w'),sort_keys=False,allow_unicode=True)\" || echo FALLBACK_WRITE_FAILED) ; exec hermes gateway run --no-supervise"]
