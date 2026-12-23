from datetime import datetime

from pydantic import AliasChoices, BaseModel, Field, field_validator


class Music(BaseModel):
    song_name: str | None = None
    artist_name: str | None = None
    uses_original_audio: bool | None = None


class Comment(BaseModel):
    text: str = ""
    likes_count: int | None = None


class CollectedComment(BaseModel):
    id: str
    account_pseudonym: str
    text: str
    likes: int | None = None
    created_at: datetime
    creator: bool = False


def normalize_collected_comment(item, pseudonym, creator_username=None):
    external_id = item.get("id")
    account_id = item.get("ownerId") or item.get("ownerUsername")
    timestamp = item.get("timestamp")
    if not external_id or not account_id or not timestamp:
        raise ValueError("Comment identity/timestamp missing")
    return CollectedComment(
        id=str(external_id),
        account_pseudonym=pseudonym(str(account_id)),
        text=item.get("text") or "",
        likes=item.get("likesCount"),
        created_at=timestamp,
        creator=bool(
            creator_username
            and str(item.get("ownerUsername", "")).casefold() == creator_username.casefold()
        ),
    )


class ReelNormalized(BaseModel):
    shortcode: str
    owner_id: str | None = None
    acquired_at: datetime | None = Field(
        default=None, validation_alias=AliasChoices("_acquired_at", "acquired_at")
    )
    url: str
    product_type: str | None = None
    title: str = ""
    caption: str = ""
    hashtags: list[str] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    likes_count: int | None = None
    comments_count: int | None = None
    play_count: int | None = None
    view_count: int | None = None
    shares_count: int | None = None
    duration: float | None = None
    timestamp: datetime | None = None
    is_pinned: bool = False
    music: Music | None = None
    tagged_users: list[str] = Field(default_factory=list)
    coauthors: list[str] = Field(default_factory=list)
    paid_partnership: bool = False
    transcript: str | None = None
    first_comment: str | None = None
    latest_comments: list[Comment] = Field(default_factory=list)

    @field_validator(
        "likes_count",
        "comments_count",
        "play_count",
        "view_count",
        "shares_count",
        mode="before",
    )
    @classmethod
    def hidden_count(cls, value):
        return None if value is None or value < 0 else value

    @field_validator("transcript", mode="before")
    @classmethod
    def empty_transcript(cls, value):
        return None if not value or str(value).strip() in {"", "."} else str(value).strip()


class ProfileNormalized(BaseModel):
    username: str
    name: str = ""
    biography: str = ""
    followers: int | None = None
    following: int | None = None
    media_count: int | None = None
    external_url: str | None = None
    is_private: bool = False


def normalize_profile(item):
    # Apify returns different keys depending on actor/search mode. Preserve
    # the handle so downstream ranking never receives anonymous candidates.
    username = (
        item.get("username")
        or item.get("ownerUsername")
        or item.get("userName")
        or item.get("handle")
        or item.get("profileUsername")
        or ""
    )
    if not username:
        url = item.get("url") or item.get("profileUrl") or item.get("webUrl") or ""
        if "instagram.com/" in str(url):
            username = str(url).rstrip("/").split("instagram.com/")[-1].split("?")[0]
    return ProfileNormalized(
        username=username,
        name=item.get("fullName") or item.get("name") or "",
        biography=item.get("biography") or "",
        followers=item.get("followersCount", item.get("followers_count")),
        following=item.get("followsCount", item.get("follows_count")),
        media_count=item.get("postsCount", item.get("media_count", item.get("posts_count"))),
        external_url=item.get("externalUrl") or item.get("external_url"),
        is_private=bool(item.get("private", False)),
    )


def normalize_reel(item):
    shortcode = item.get("shortCode") or item.get("shortcode")
    if not shortcode:
        raise ValueError("Missing reel shortcode")

    def names(values):
        return [v.get("username", "") if isinstance(v, dict) else str(v) for v in (values or [])]

    caption = item.get("caption") or ""
    title = (item.get("title") or caption.split("\n", 1)[0]).strip()[:180]
    return ReelNormalized(
        shortcode=shortcode,
        owner_id=str(item.get("ownerId") or item.get("ownerUsername"))
        if (item.get("ownerId") or item.get("ownerUsername"))
        else None,
        url=f"https://www.instagram.com/reel/{shortcode}/",
        product_type=item.get("productType"),
        title=title,
        caption=caption,
        hashtags=item.get("hashtags") or [],
        mentions=item.get("mentions") or [],
        likes_count=item.get("likesCount"),
        comments_count=item.get("commentsCount"),
        play_count=item.get("videoPlayCount"),
        view_count=item.get("videoViewCount"),
        shares_count=item.get("sharesCount")
        if item.get("sharesCount") is not None
        else item.get("videoShareCount"),
        duration=item.get("videoDuration"),
        timestamp=item.get("timestamp"),
        is_pinned=bool(item.get("isPinned")),
        music=item.get("musicInfo"),
        tagged_users=names(item.get("taggedUsers")),
        coauthors=names(item.get("coauthorProducers")),
        paid_partnership=bool(item.get("paidPartnership")),
        transcript=item.get("transcript"),
        first_comment=item.get("firstComment"),
        latest_comments=[
            Comment(text=c.get("text") or "", likes_count=c.get("likesCount"))
            for c in (item.get("latestComments") or [])[:10]
        ],
    )
