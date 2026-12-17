"""Compatibility entry point for the offline suite."""
if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main(["-q", "tests"]))
