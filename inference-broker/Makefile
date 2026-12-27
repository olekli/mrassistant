# A rehearsal build can only connect to a loopback test server.
CARGO_TARGET_DIR ?= $(CURDIR)/target
export CARGO_TARGET_DIR
BROKER = $(CARGO_TARGET_DIR)/debug/inference-broker

.PHONY: test check release
test:
	cargo test --locked
	cargo build --locked --features rehearsal
	python3 -B tests/https.py "$(BROKER)"
	python3 -B tests/contract.py "$(BROKER)"

check:
	cargo fmt --check
	cargo clippy --locked --all-targets --all-features -- -D warnings

release:
	cargo build --release --locked --no-default-features
