from sqlalchemy import func, select
from sqlalchemy.sql.selectable import Subquery

from ..models import Vote, VoteTarget


def quality_score(text: str) -> int:
    t = text.strip()
    if not t:
        return 0
    length = min(40, len(t) // 8, max(0, 40 - (len(t) - 1400) // 50))
    features = ["\n- ", "\n* ", "\n1.", "结论", "依据", "方法", "步骤", "风险", "建议"]
    structure = min(35, sum(5 for feature in features if feature in t))
    readability = max(0, 25 - max(0, len(t) // len(t.splitlines()) - 48) // 4)
    return length + structure + readability


def votes_for(kind: VoteTarget) -> Subquery:
    return (
        select(Vote.target_id.label("target"), func.sum(Vote.value).label("score"))
        .where(Vote.target_type == kind)
        .group_by(Vote.target_id)
        .subquery()
    )
