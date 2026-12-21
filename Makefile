.PHONY: dev bot morning midday eod chart url addnews test

FORCE_FLAG := $(if $(FORCE),--force,)

dev: bot

bot:
	uv run python -m src.bot

morning:
	uv run python -m src.morning --send-telegram $(FORCE_FLAG)

midday:
	uv run python -m src.midday --send-telegram $(FORCE_FLAG)

eod:
	uv run python -m src.main run --send-telegram $(FORCE_FLAG)

chart:
	uv run python -m src.market_chart --send-telegram

url:
	uv run python -m src.news_url "$(URL)"

addnews:
	uv run python -m src.news_url "$(URL)" --add

test:
	uv run pytest -v
