import uuid

from pydantic import BaseModel


class WishlistStateOut(BaseModel):
    artwork_id: uuid.UUID
    in_wishlist: bool
