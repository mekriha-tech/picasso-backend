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
    # True iff the account has a password (Google-only accounts do not). Never the hash itself.
    has_password: bool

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
    has_password: bool
    # the caller's artist_profiles.id, or null when they have no profile
    artist_profile_id: uuid.UUID | None = None


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str


class PasswordSetRequest(BaseModel):
    # A Google ID token obtained moments ago; same size cap as GoogleLoginRequest.id_token.
    google_credential: str = Field(min_length=1, max_length=8192)
    new_password: str
