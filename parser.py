import re
import os


class _SafeNameDict(dict):
    """format_map helper: unknown {variables} stay as written instead of raising."""
    def __missing__(self, key):
        return "{" + key + "}"


class SmartAnimeParser:
    """
    4-Layer Pro Regex Engine:
    Layer 1: Original text se sahi Video Quality (480p, 720p, 1080p, 4K) aur Extension (.mkv/.mp4) nikalna.
    Layer 2: Trap numbers (Q480p, x264, 10bit, 2026, CRC32 hash) ko clean karna taaki Episode number kabhi galat na ho.
    Layer 3: Har tarah ke format (S01E01, Q480p Episode 1, - 05, Ep 03) se Season aur Episode nikalna.
    Layer 4: Ekdam saaf-suthra Final Filename banana -> [S01E01] Title [480p] @Tag.mkv
    """

    # =========================================================================
    # LAYER 1: QUALITY & EXTENSION EXTRACTOR
    # =========================================================================
    @staticmethod
    def extract_quality(text: str) -> str:
        """Q480p, 480p, 720p, 1080p, FHD, 4K wagairah me se exact quality nikalega"""
        if not text:
            return "HD"

        # 2160p / 4K check
        if re.search(r"(?i)\b(?:q?2160p|4k|uhd)\b", text):
            return "4K"
        # 1080p / FHD check
        if re.search(r"(?i)\b(?:q?1080p|1080i|fhd)\b", text):
            return "1080p"
        # 720p / HD check
        if re.search(r"(?i)\b(?:q?720p|720i)\b", text):
            return "720p"
        # 540p check
        if re.search(r"(?i)\b(?:q?540p)\b", text):
            return "540p"
        # 480p / Q480p check
        if re.search(r"(?i)\b(?:q?480p|480i|sd)\b", text):
            return "480p"
        # 360p check
        if re.search(r"(?i)\b(?:q?360p)\b", text):
            return "360p"

        return "HD"

    @staticmethod
    def extract_extension(filename: str) -> str:
        """Original file se .mkv ya .mp4 extension detect karega (Default: .mkv)"""
        if not filename:
            return "mkv"
        _, ext = os.path.splitext(filename)
        ext = ext.lower().replace(".", "").strip()
        if ext in ["mkv", "mp4", "avi", "webm", "mov", "flv"]:
            return ext
        return "mkv"

    # =========================================================================
    # LAYER 2: TRAP & JUNK NUMBER CLEANER (Galti Rokne Wala Filter)
    # =========================================================================
    @staticmethod
    def clean_trap_numbers(text: str) -> str:
        """
        Episode dhoondhne se pehle 480p, x264, 10bit, 2.0, 2026 jaise numbers ko
        hata dega taaki bot galti se 480 ya 264 ko Episode number na samajh le!
        """
        if not text:
            return ""

        cleaned = text

        # 1. File extension (.mkv, .mp4) hatao
        cleaned = re.sub(r"(?i)\.(mkv|mp4|avi|webm|mov|flv)\b", " ", cleaned)

        # 2. Telegram usernames (@channel) aur links hatao
        cleaned = re.sub(r"@\w+", " ", cleaned)
        cleaned = re.sub(r"https?://\S+|t\.me/\S+", " ", cleaned)

        # 3. CRC32 Video Hashes jaise [A1B2C3D4] ya (8F9E0A1B) hatao
        cleaned = re.sub(r"[\[\(][0-9A-Fa-f]{8}[\]\)]", " ", cleaned)

        # 4. Resolutions (Q480p, 480p, 720p, 1080p, 2160p, 4K, 1920x1080) hatao
        cleaned = re.sub(r"(?i)\b(?:q?\d{3,4}[pi]|4k|2k|uhd|fhd|hd|sd|\d{3,4}x\d{3,4})\b", " ", cleaned)

        # 5. Video Codecs aur Bit-depth (x264, x265, H.264, H.265, HEVC, 10bit, 8bit, AV1) hatao
        cleaned = re.sub(r"(?i)\b(?:[xh]\.?26[45]|hevc|avc|av1|10\s*-?bit|8\s*-?bit|hdr10\+?)\b", " ", cleaned)

        # 6. Audio Codecs aur Channels (AAC2.0, DDP5.1, 5.1, 2.0, 7.1, Dual Audio) hatao
        cleaned = re.sub(
            r"(?i)\b(?:aac|ddp?|ac3|eac3|flac|opus|mp3)?\s*(?:2\.0|5\.1|7\.1)\b",
            " ",
            cleaned
        )

        # 7. Release Years (1990 se 2035 tak) hatao
        cleaned = re.sub(r"\b(?:19\d{2}|20[0-3]\d)\b", " ", cleaned)

        # 8. File Size agar naam me likha ho (e.g. 250MB, 1.2GB) toh hatao
        cleaned = re.sub(r"(?i)\b\d+(?:\.\d+)?\s*(?:mb|gb|kb)\b", " ", cleaned)

        return cleaned

    # =========================================================================
    # LAYER 3: MULTI-PATTERN SEASON & EPISODE DETECTOR
    # =========================================================================
    @classmethod
    def extract_season_and_episode(cls, text: str, default_season: str = "S01") -> tuple:
        """
        Har tarah ke anime title se exact (Season_Num, Episode_Num) nikalega.
        Example Output: (1, 1) -> S01, E01
        """
        # Default season me se number nikalo (jaise "S02" -> 2)
        def_s_match = re.search(r"(\d+)", str(default_season))
        season_num = int(def_s_match.group(1)) if def_s_match else 1
        episode_num = None

        cleaned = cls.clean_trap_numbers(text)

        # ---------------------------------------------------------------------
        # PATTERN 1: Standard S01E01, S1E1, S01 E05, S01.EP02, S01_Ep_03
        # (Sabse pehle isko check karega kyunki yeh sabse pakka format hota hai)
        # ---------------------------------------------------------------------
        match_s_e = re.search(
            r"(?i)\bS(?:eason)?\s*0*(\d{1,2})\s*[\.\-\_ ]*\s*E(?:P|p|pisode)?\s*0*(\d{1,4})\b",
            cleaned
        )
        if match_s_e:
            season_num = int(match_s_e.group(1))
            episode_num = int(match_s_e.group(2))
            return season_num, episode_num

        # ---------------------------------------------------------------------
        # PATTERN 2: "Season 1 Episode 5" ya "S2 - Episode 12" (Door-door likha ho)
        # ---------------------------------------------------------------------
        match_season = re.search(r"(?i)\b(?:Season|S)\s*[\.\-\_ :]*0*(\d{1,2})\b", cleaned)
        if match_season:
            season_num = int(match_season.group(1))

        # ---------------------------------------------------------------------
        # PATTERN 3: Explicit Episode Keyword ("Q480p Episode 1", "Ep 05", "EP-12", "E04")
        # ---------------------------------------------------------------------
        match_ep = re.search(
            r"(?i)\b(?:Episode|Ep|EP|E)\s*[\.\-\_ :#]*0*(\d{1,4})(?:v\d)?\b",
            cleaned
        )
        if match_ep:
            episode_num = int(match_ep.group(1))
            return season_num, episode_num

        # ---------------------------------------------------------------------
        # PATTERN 4: Anime Dash / Bracket Numbering ("Solo Leveling - 05", "[05]")
        # ---------------------------------------------------------------------
        match_dash = re.search(
            r"(?:[\-\~]\s*|\[\s*)0*(\d{1,4})(?:v\d)?(?:\s*[\]\-\_\.]|\s+|$)",
            cleaned
        )
        if match_dash:
            episode_num = int(match_dash.group(1))
            return season_num, episode_num

        # ---------------------------------------------------------------------
        # PATTERN 5: Last Resort Standalone Number (Agar sirf "Solo Leveling 05" likha ho)
        # ---------------------------------------------------------------------
        standalone_nums = re.findall(r"\b0*(\d{1,4})\b", cleaned)
        if standalone_nums:
            # Aakhri valid number ko episode maanega
            episode_num = int(standalone_nums[-1])

        return season_num, episode_num

    # =========================================================================
    # LAYER 4: FINAL CLEAN FILENAME BUILDER
    # =========================================================================
    @classmethod
    def build_clean_filename(
        cls,
        raw_text: str,
        anime_title: str,
        default_season: str = "S01",
        custom_tag: str = "@FlyTon_Anime",
        original_filename: str = "video.mkv",
        episode_offset: int = 0,
        name_template: str = ""
    ) -> dict:
        """
        Saari layers chala kar final clean file name aur metadata dictionary return karega.
        Output Example:
        {
            "file_name": "[S01E01] Solo Leveling [480p] @FlyTon_Anime.mkv",
            "season": "S01",
            "episode": "01",   # "00" when no episode number (Movie/OVA)
            "quality": "480p",
            "ext": "mkv"
        }
        """
        combined_text = f"{original_filename or ''} {raw_text or ''}".strip()

        # 1. Quality aur Extension nikalo
        quality = cls.extract_quality(combined_text)
        ext = cls.extract_extension(original_filename)

        # 2. Season aur Episode nikalo
        s_num, ep_num = cls.extract_season_and_episode(combined_text, default_season)

        season_str = f"S{s_num:02d}"

        # Optional per-anime episode offset (e.g. source Ep 25 -> Ep 1 with offset -24). Default 0 = unchanged.
        if ep_num is not None and episode_offset:
            shifted = ep_num + int(episode_offset)
            if shifted >= 1:
                ep_num = shifted

        if ep_num is not None:
            # Agar episode 1 se 99 hai toh 2 digit (01), agar 100+ hai toh pura (105)
            ep_str = f"{ep_num:02d}"
            se_badge = f"[{season_str}E{ep_str}]"
        else:
            # Episode number nahi mila (Movie / OVA / Special) -> "00"
            ep_str = "00"
            se_badge = f"[{season_str}]"

        # 3. Clean Title aur Tag jod kar Final Name banao
        clean_title = anime_title.strip()
        clean_tag = custom_tag.strip()

        final_name = None
        if name_template and name_template.strip():
            # Optional custom file name format (/set_filename). Empty = default format below.
            tpl = name_template.strip()
            if "{ext}" not in tpl:
                tpl += ".{ext}"
            try:
                final_name = tpl.format_map(_SafeNameDict(
                    badge=se_badge, season=season_str, episode=ep_str,
                    title=clean_title, quality=quality, tag=clean_tag, ext=ext
                ))
            except Exception:
                final_name = None

        if not final_name:
            if clean_tag:
                final_name = f"{se_badge} {clean_title} [{quality}] {clean_tag}.{ext}"
            else:
                final_name = f"{se_badge} {clean_title} [{quality}].{ext}"

        # Telegram/Linux illegal characters (/ \ : * ? " < > |) ko safe banao
        final_name = re.sub(r'[\\/*?:"<>|]', "", final_name)
        final_name = re.sub(r"\s+", " ", final_name).strip()

        return {
            "file_name": final_name,
            "season": season_str,
            "episode": ep_str,
            "quality": quality,
            "ext": ext
        }

    # =========================================================================
    # HELPER: TELEGRAM MESSAGE SE FILE INFO NIKALNA
    # =========================================================================
    @classmethod
    def parse_telegram_message(
        cls,
        message,
        anime_title: str,
        default_season: str = "S01",
        custom_tag: str = "@FlyTon_Anime",
        episode_offset: int = 0,
        name_template: str = ""
    ) -> dict:
        """
        Pyrogram/Pyrofork ke Message object se direct file_name aur caption padh kar
        Smart Filename generate karega.
        """
        orig_filename = "video.mkv"
        if getattr(message, "document", None) and message.document.file_name:
            orig_filename = message.document.file_name
        elif getattr(message, "video", None) and message.video.file_name:
            orig_filename = message.video.file_name

        caption_or_text = getattr(message, "caption", None) or getattr(message, "text", None) or ""

        return cls.build_clean_filename(
            raw_text=caption_or_text,
            anime_title=anime_title,
            default_season=default_season,
            custom_tag=custom_tag,
            original_filename=orig_filename,
            episode_offset=episode_offset,
            name_template=name_template
        )


# Global Parser Object
parser = SmartAnimeParser()
