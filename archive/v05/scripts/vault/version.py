"""发布构建写入的版本能力；与 SKILL.md 和 GITHUB_URL.txt 同版。"""
VERSION = "v05"
CAPABILITIES = ('ingest', 'dedupe', 'permission', 'readback', 'policy', 'metadata', 'versions', 'search')
_ENABLED = frozenset(CAPABILITIES)

def enabled(name: str) -> bool:
    return name in _ENABLED
