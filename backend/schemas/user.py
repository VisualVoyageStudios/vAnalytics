from pydantic import BaseModel, EmailStr, field_validator

MAX_PASSWORD_BYTES = 72  # bcrypt limit


def _check_new_password(v: str) -> str:
    if len(v) < 8:
        raise ValueError("Password must be at least 8 characters")
    if len(v.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError("Password is too long (max 72 bytes)")
    return v


class UserRegister(BaseModel):

    email: EmailStr
    password: str

    @field_validator("email")
    @classmethod
    def _lower_email(cls, v):
        return str(v).strip().lower()

    @field_validator("password")
    @classmethod
    def _password_rules(cls, v):
        return _check_new_password(v)


class UserLogin(BaseModel):

    email: EmailStr
    password: str

    @field_validator("email")
    @classmethod
    def _lower_email(cls, v):
        return str(v).strip().lower()


class ChangePassword(BaseModel):

    # Not required for Google-only accounts that are setting a first password
    current_password: str = ""
    new_password: str

    @field_validator("new_password")
    @classmethod
    def _password_rules(cls, v):
        return _check_new_password(v)
