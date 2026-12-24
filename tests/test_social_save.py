"""
Unit tests for POST /social/save: it updates the post with that external_id
instead of adding another. Hermetic SQLite, no network, no LLM.
"""

import asyncio
from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import Base, SocialPost
from routes.social import SocialPostSaveRequest, save_social_post

USER = {"email": "h@example.com"}


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'social.db'}")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def save(db, **fields):
    payload = SocialPostSaveRequest(date_for=str(date.today()), **fields)
    return asyncio.run(save_social_post(payload, db, USER))


TOPIC = "Se tapan los goteros → Filtro de anillos"


def test_save_updates_the_post_with_that_external_id(db):
    post = SocialPost(
        date_for=date.today(),
        caption="Test",
        topic=TOPIC,
        topic_hash="x",
        external_id="test-123",
        formatted_content={"id": "test-123"},
    )
    db.add(post)
    db.commit()

    save(db, caption="Updated", topic=TOPIC, formatted_content={"id": "test-123"})

    posts = db.query(SocialPost).filter(SocialPost.external_id == "test-123").all()
    assert [(p.id, p.caption) for p in posts] == [(post.id, "Updated")]


def test_save_sets_external_id_on_a_new_post(db):
    save(db, caption="New post", topic=TOPIC, formatted_content={"id": "new-456"})
    saved = db.query(SocialPost).filter(SocialPost.external_id == "new-456").one()
    assert saved.caption == "New post"


def test_save_needs_a_topic(db):
    with pytest.raises(HTTPException) as e:
        save(db, caption="Sin tema", topic="", formatted_content={"id": "x"})
    assert e.value.status_code == 400
