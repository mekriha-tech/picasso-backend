from pydantic import BaseModel, Field
import uuid

# What the API expects to receive when someone registers
class UserCreate(BaseModel):
    email: str
    password: str
    full_name: str

# What the API will safely return back (notice we hide the password!)
class UserResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    is_admin: bool
    must_change_password: bool = False

    class Config:
        from_attributes = True

# Add this below your existing UserResponse class
class RegisterResponse(BaseModel):
    user: UserResponse
    access_token: str
    token_type: str = "bearer"


class EmailCheckRequest(BaseModel):
    email: str

class EmailCheckResponse(BaseModel):
    exists: bool


class LoginRequest(BaseModel):
    email: str
    password: str


class GoogleLoginRequest(BaseModel):
    # Google ID tokens are around 1-2 KB; the cap only stops absurd bodies.
    id_token: str = Field(min_length=1, max_length=8192)


class MeResponse(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    avatar_url: str | None
    is_admin: bool
    artist_status: str
    must_change_password: bool = False
    # artist_profiles doesn't exist yet - always null until that table lands
    artist_profile_id: uuid.UUID | None = None


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str
