"""Run python -m scripts.seed_members to add three fictional family members."""
from contextlib import closing
from sqlite3 import IntegrityError

from app.config import Settings
from app.db.database import connect
from app.db.repositories import MemberRepository


def main():
    path = Settings().database_path
    with closing(connect(path)) as db:
        members = MemberRepository(db)
        for phone, name, aliases in (
            ("12025550101", "妈妈", ["我妈", "老妈"]),
            ("12025550102", "爸爸", ["我爸", "老爸"]),
            ("12025550103", "我", []),
        ):
            try:
                members.create(phone, name, aliases=aliases)
            except IntegrityError:
                if members.get_by_phone(phone) is None:
                    raise


if __name__ == "__main__":
    main()
