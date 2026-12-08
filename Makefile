.PHONY: test check run

test:
	python3 -m unittest discover -s tests -v

check:
	python3 -m py_compile bot.py db.py iis.py

run:
	python3 bot.py
