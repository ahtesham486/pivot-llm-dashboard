from app.schemas.normalized import normalize_reel


def test_hidden_likes_missing_transcripts_and_no_cdn():
    reel = normalize_reel(
        {
            "shortCode": "DZ5abc",
            "likesCount": -1,
            "transcript": ".",
            "videoPlayCount": 41000,
            "caption": "Try this hook",
            "videoUrl": "https://signed/secret",
            "displayUrl": "https://signed/image",
            "musicInfo": {"song_name": "Original", "uses_original_audio": True},
            "taggedUsers": [{"username": "friend", "profile_pic_url": "https://cdn"}],
        }
    )
    assert reel.likes_count is None
    assert reel.transcript is None
    assert reel.play_count == 41000
    assert "signed" not in reel.model_dump_json()
    assert "cdn" not in reel.model_dump_json()
