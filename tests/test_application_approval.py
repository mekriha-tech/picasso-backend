"""Approving an application inserts a profile, artworks and images in one transaction; runs with
foreign keys enforced so a wrong insert order fails here instead of in Postgres."""
from sqlalchemy import select

from app.models.application_work import ApplicationWork
from app.models.artist_application import ApplicationStatus, ArtistApplication
from app.models.artwork import Artwork
from app.models.artwork_image import ArtworkImage
from app.models.user import User
from app.services import artist_applications


def test_approve_application_respects_foreign_keys(harness):
    async def go():
        async with harness.session() as s:
            applicant = User(email="applicant@x.test", full_name="A")
            admin = User(email="admin@x.test", full_name="B", is_admin=True)
            s.add_all([applicant, admin])
            await s.flush()
            application = ArtistApplication(
                user_id=applicant.id, status=ApplicationStatus.submitted, full_name="New Artist",
                location="Pune", primary_medium="Oil",
            )
            s.add(application)
            await s.flush()
            s.add_all([
                ApplicationWork(
                    application_id=application.id, slot_index=i, title=f"Work {i}",
                    image_url=f"https://img.test/{i}.jpg",
                )
                for i in range(3)
            ])
            await s.commit()

            profile = await artist_applications.approve_application(s, application, admin)

            artworks = (await s.execute(select(Artwork))).scalars().all()
            images = (await s.execute(select(ArtworkImage))).scalars().all()
            assert {a.artist_id for a in artworks} == {profile.id}
            assert {i.artwork_id for i in images} == {a.id for a in artworks}
            assert len(images) == 3

    harness.run(go())
