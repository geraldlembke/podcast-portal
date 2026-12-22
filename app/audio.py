"""Audio-Verarbeitung mit ffmpeg: Lautstärke angleichen, Intro/Outro/Werbespots fest einbauen, MP3 erzeugen.
Die Originalaufnahme bleibt unverändert liegen."""
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class AudioError(RuntimeError):
    pass


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if p.returncode != 0:
        raise AudioError(f"{cmd[0]} fehlgeschlagen: {p.stderr[-800:]}")
    return p


def probe_duration(path: Path | str) -> float:
    p = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nk=1:nw=1", str(path)])
    try:
        return float(p.stdout.strip())
    except ValueError:
        raise AudioError("Die Datei enthält kein lesbares Audio.")


def measure_loudness(src: Path, target: float) -> dict:
    p = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(src), "-af",
         f"loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json", "-vn", "-f", "null", "-"],
        capture_output=True, text=True, errors="replace")
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p.stderr, re.S)
    if p.returncode != 0 or not m:
        raise AudioError("Lautstärke konnte nicht gemessen werden: " + p.stderr[-400:])
    return json.loads(m.group(0))


def to_wav(src: Path, dst: Path, normalize: bool, target: float) -> None:
    """Wandelt in 44,1 kHz Stereo um. Mit normalize wird auf den Zielwert (LUFS) angeglichen, zweistufig und genau."""
    af = []
    if normalize:
        m = measure_loudness(src, target)
        if m.get("input_i") in ("-inf", None):
            raise AudioError("Die Datei ist stumm.")
        af = ["-af", (f"loudnorm=I={target}:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
                      f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:"
                      f"offset={m['target_offset']}:linear=true")]
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-vn", *af,
          "-ar", "44100", "-ac", "2", "-c:a", "pcm_s16le", str(dst)])


def cut_wav(src: Path, dst: Path, start: float, end: float | None) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-ss", f"{start:.3f}"]
    if end is not None:
        cmd += ["-to", f"{end:.3f}"]
    _run(cmd + ["-c:a", "pcm_s16le", str(dst)])


@dataclass
class Part:
    kind: str            # pre | intro | main | mid | outro | post
    path: Path
    length: float = 0.0
    orig_start: float | None = None   # nur bei main: Startzeit in der Originalaufnahme
    final_start: float = 0.0


@dataclass
class BuildResult:
    duration: float
    parts: list[Part] = field(default_factory=list)

    def to_final_time(self, orig_t: float) -> float:
        """Rechnet eine Zeit der Originalaufnahme in die Zeit der fertigen Datei um (Kapitelmarken)."""
        last = None
        for p in self.parts:
            if p.kind == "main" and p.orig_start is not None and p.orig_start <= orig_t + 1e-6:
                last = p
        if last is None:
            return orig_t
        return last.final_start + (orig_t - last.orig_start)


def build_episode(orig: Path, out_mp3: Path, workdir: Path, *, intro: Path | None, outro: Path | None,
                  pre: list[Path], mid: list[tuple[Path, float]], post: list[Path],
                  normalize: bool, target: float, bitrate: int, title: str = "", artist: str = "",
                  keep_main: bool = False, after_intro: list[Path] | None = None, trim: float = 0.0,
                  trim_end: float = 0.0) -> BuildResult:
    workdir.mkdir(parents=True, exist_ok=True)
    main_wav = workdir / "main.wav"
    # keep_main: fertige Folge in ihrer Lautstärke lassen, nur die Zusätze an target anpassen
    to_wav(orig, main_wav, normalize and not keep_main, target)
    if trim > 0:  # altes Intro am Anfang der Aufnahme weglassen
        trimmed = workdir / "main_trim.wav"
        cut_wav(main_wav, trimmed, trim, None)
        main_wav = trimmed
    else:
        trim = 0.0
    if trim_end > 0:  # altes Outro und überlange Schlusspause am Ende weglassen
        full = probe_duration(main_wav)
        keep = full - trim_end
        if keep > 5:
            ended = workdir / "main_end.wav"
            _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(main_wav), "-t", f"{keep:.3f}",
                  "-af", f"afade=t=out:st={max(0.0, keep - 0.12):.3f}:d=0.12", "-c:a", "pcm_s16le", str(ended)])
            main_wav = ended
    main_len = probe_duration(main_wav)

    def prep(src: Path, name: str) -> Path:
        dst = workdir / f"{name}.wav"
        to_wav(src, dst, normalize or keep_main, target)
        return dst

    parts: list[Part] = []
    for i, s in enumerate(pre):
        parts.append(Part("pre", prep(s, f"pre{i}")))
    if intro:
        parts.append(Part("intro", prep(intro, "intro")))
    for i, s in enumerate(after_intro or []):
        parts.append(Part("pre", prep(s, f"after{i}")))

    cuts = sorted([(max(0.0, min(t - trim, main_len)), s) for s, t in mid], key=lambda x: x[0])
    pos = 0.0
    for i, (t, spot) in enumerate(cuts):
        seg = workdir / f"main{i}.wav"
        cut_wav(main_wav, seg, pos, t)
        parts.append(Part("main", seg, orig_start=pos + trim))
        parts.append(Part("mid", prep(spot, f"mid{i}")))
        pos = t
    seg = workdir / f"main{len(cuts)}.wav"
    cut_wav(main_wav, seg, pos, None)
    parts.append(Part("main", seg, orig_start=pos + trim))

    if outro:
        parts.append(Part("outro", prep(outro, "outro")))
    for i, s in enumerate(post):
        parts.append(Part("post", prep(s, f"post{i}")))

    t = 0.0
    for p in parts:
        p.length = probe_duration(p.path)
        p.final_start = t
        t += p.length

    lst = workdir / "list.txt"
    lst.write_text("".join(f"file '{p.path}'\n" for p in parts))
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
           "-c:a", "libmp3lame", "-b:a", f"{bitrate}k", "-ar", "44100", "-ac", "2", "-id3v2_version", "3"]
    if title:
        cmd += ["-metadata", f"title={title}"]
    if artist:
        cmd += ["-metadata", f"artist={artist}"]
    _run(cmd + [str(out_mp3)])
    return BuildResult(duration=probe_duration(out_mp3), parts=parts)


def write_id3_chapters(path: Path, chapters: list[tuple[float, str]], duration: float) -> None:
    """Schreibt Kapitel (CHAP/CTOC) in die ID3-Kopfzeile einer MP3. Der Ton wird nicht neu berechnet."""
    from mutagen.id3 import ID3, ID3NoHeaderError, CHAP, CTOC, CTOCFlags, TIT2
    try:
        tags = ID3(str(path))
    except ID3NoHeaderError:
        tags = ID3()
    for key in [k for k in tags.keys() if k.startswith(("CHAP", "CTOC"))]:
        del tags[key]
    chapters = sorted(chapters)
    if chapters:
        ids = []
        total_ms = int(round(duration * 1000))
        for i, (start, title) in enumerate(chapters):
            end = chapters[i + 1][0] if i + 1 < len(chapters) else duration
            cid = f"chp{i}"
            ids.append(cid)
            tags.add(CHAP(element_id=cid, start_time=int(round(start * 1000)), end_time=max(int(round(end * 1000)), total_ms if i + 1 == len(chapters) else 0),
                          start_offset=0xFFFFFFFF, end_offset=0xFFFFFFFF, sub_frames=[TIT2(encoding=3, text=[title])]))
        tags.add(CTOC(element_id="toc", flags=CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED, child_element_ids=ids,
                      sub_frames=[TIT2(encoding=3, text=["Kapitel"])]))
    tags.save(str(path), v2_version=3)
