import pytest

import config


@pytest.mark.asyncio
async def test_config_edge_cases():
    """Test config parsing edge cases"""
    import os

    # Test _ints
    assert config._ints("1,2,3") == [1, 2, 3]
    assert config._ints(" 1 , 2 , 3 ") == [1, 2, 3]
    assert config._ints("") == []
    assert config._ints("   ") == []

    # Test _bool
    os.environ["TEST_BOOL_TRUE"] = "1"
    assert config._bool("TEST_BOOL_TRUE", False) is True

    os.environ["TEST_BOOL_FALSE"] = "0"
    assert config._bool("TEST_BOOL_FALSE", True) is False

    os.environ["TEST_BOOL_YES"] = "yes"
    assert config._bool("TEST_BOOL_YES", False) is True

    os.environ["TEST_BOOL_NO"] = "no"
    assert config._bool("TEST_BOOL_NO", True) is False

    # Missing key returns default
    assert config._bool("NONEXISTENT_KEY", True) is True
    assert config._bool("NONEXISTENT_KEY", False) is False
