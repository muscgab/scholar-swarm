"""智能体包：按角色拆分为 common / verifier / analyst / auditor / arbiter / eco，
并通过 __init__.py 保持与原 swarm.agents 单文件 100% 兼容的导出接口。
"""
from .common import *  # noqa: F401,F403
from .common import _mnorm, _norm, _short, _tool  # noqa: F401
from .verifier import *  # noqa: F401,F403
from .verifier import _PLAIN_MEMBERSHIP_RE, _squash, _vtool  # noqa: F401
from .analyst import *  # noqa: F401,F403
from .auditor import *  # noqa: F401,F403
from .arbiter import *  # noqa: F401,F403
from .eco import *  # noqa: F401,F403
from .eco import _URL_IN_TEXT_RE, _extract_urls_from_text  # noqa: F401
