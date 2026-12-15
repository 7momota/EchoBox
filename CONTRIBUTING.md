# Contributing to EchoBox · 参与贡献

Please start with an issue describing the workflow and expected result. For bugs include the revision, operating system, reproduction steps and a minimal synthetic example. [Report security issues privately](SECURITY.md).

欢迎用中文或英文反馈。请使用临时数据库和模拟内容复现问题。不要提交个人收藏、真实服务地址、私密配置、密钥、安装包或签名文件。

## Backend checks

Use Python 3.12 and uv 0.13.15. From `backend/` run the following commands.

```sh
uv lock --check
uv sync --frozen --extra dev --extra playwright --no-install-project
uv run --no-sync ruff check app tests
uv run --no-sync python -m mypy app/core/security.py app/core/devices.py app/services/pair_gate.py app/core/http_client.py app/core/net_guard.py
uv run --no-sync python -m pytest -q --cov=app --cov-report=term --cov-fail-under=70
uv run --no-sync python -m playwright install chromium
uv run --no-sync python check_mobile.py
uv audit --frozen
```

The audit queries a public advisory service with dependency metadata. For a dependency change, update `pyproject.toml` and regenerate `uv.lock` using the public PyPI index. Review the lock diff, including registry hosts. Keep secrets out of URLs.

Add a regression test that fails on the previous revision. For schema changes, run initialization twice against a populated fixture and verify existing notes, IDs, attachments and settings. For UI changes, exercise narrow and wide screens, keyboard navigation and a failed request. Describe which checks ran in the pull request. Avoid unrelated formatting changes.
