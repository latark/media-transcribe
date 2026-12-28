//! `tinyasr-cli` — расшифровка одной записи моделью TinyASR отдельным процессом (GPL-3.0-or-later, README.md).
//!
//! ```text
//! tinyasr-cli --model M.tzf --vad silero_vad.onnx --lang ru --audio A.wav --out words.json
//!             [--progress P.jsonl] [--hotword ТЕРМИН]… [--threads N]
//! ```
//!
//! Вход — wav 16 кГц, моно, PCM 16 бит; `--lang` — ровно один язык из пакета модели. Итог (атомарно, через
//! `<out>.part`) — тот же контракт, что у остальных моделей media-transcribe на Mac: `{"model": "tinyasr",
//! "words": [{"w", "s", "e"}], "pieces", "duration", "load_seconds", "wall_seconds",
//! "peak_bytes", "hotwords"}`; `s` и `e` — секунды от начала записи. Ход — строками JSON `{"progress", "label"}` в файл `--progress`. Ошибка — текст в
//! stderr и код 1.

use std::fs::{self, File, OpenOptions};
use std::io::{self, BufReader, Read, Seek, SeekFrom, Write};
use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Instant;

use serde_json::json;

const RATE: u32 = tinyasr::SAMPLE_RATE;
/// Сколько звука читается за раз: память не растёт с длиной записи, ход виден.
const CHUNK_SAMPLES: usize = RATE as usize * 30;
const MAX_THREADS: usize = 4;
const USAGE: &str = "tinyasr-cli --model M.tzf --vad silero_vad.onnx --lang L --audio A.wav --out O.json \
[--progress P.jsonl] [--hotword TERM]... [--threads N] | --version";

/// Начало `struct rusage` macOS: два `timeval`, за ними `ru_maxrss` (в байтах); хвост не читается.
#[repr(C)]
struct Rusage {
    times: [i64; 4],
    maxrss: i64,
    rest: [i64; 13],
}

unsafe extern "C" {
    fn getrusage(who: i32, usage: *mut Rusage) -> i32;
}

/// Пик памяти процесса, байт.
fn peak_bytes() -> Option<i64> {
    let mut usage = Rusage { times: [0; 4], maxrss: 0, rest: [0; 13] };
    // SAFETY: структура нужного размера (144 байта), 0 — RUSAGE_SELF.
    (unsafe { getrusage(0, &mut usage) } == 0).then_some(usage.maxrss)
}

#[derive(Debug, Default, PartialEq)]
struct Args {
    model: PathBuf,
    vad: PathBuf,
    lang: String,
    audio: PathBuf,
    out: PathBuf,
    progress: Option<PathBuf>,
    hotwords: Vec<String>,
    threads: Option<usize>,
}

fn parse(args: impl IntoIterator<Item = String>) -> Result<Args, String> {
    let mut got = Args::default();
    let mut it = args.into_iter();
    while let Some(flag) = it.next() {
        let value = it.next().ok_or_else(|| format!("{flag}: нет значения; {USAGE}"))?;
        match flag.as_str() {
            "--model" => got.model = value.into(),
            "--vad" => got.vad = value.into(),
            "--lang" => got.lang = value,
            "--audio" => got.audio = value.into(),
            "--out" => got.out = value.into(),
            "--progress" => got.progress = Some(value.into()),
            "--hotword" => got.hotwords.push(value),
            "--threads" => got.threads = Some(value.parse().map_err(|_| format!("--threads: не число: {value}"))?),
            _ => return Err(format!("неизвестный аргумент {flag}; {USAGE}")),
        }
    }
    let required = [
        ("--model", got.model.as_os_str().is_empty()),
        ("--vad", got.vad.as_os_str().is_empty()),
        ("--lang", got.lang.is_empty()),
        ("--audio", got.audio.as_os_str().is_empty()),
        ("--out", got.out.as_os_str().is_empty()),
    ];
    match required.iter().find(|(_, missing)| *missing) {
        Some((flag, _)) => Err(format!("нужен {flag}; {USAGE}")),
        None => Ok(got),
    }
}

/// Отсчёты wav-файла порциями: файл целиком в память не читается.
struct Wav<R> {
    input: R,
    left: u64, // байт данных ещё не прочитано
    samples: u64,
}

impl<R: Read + Seek> Wav<R> {
    fn open(mut input: R) -> Result<Wav<R>, String> {
        let bad = |why: &str| format!("вход не тот: {why} (нужен wav 16 кГц, моно, PCM 16 бит)");
        let io = |e: io::Error| format!("вход не читается: {e}");
        let size = input.seek(SeekFrom::End(0)).map_err(io)?;
        input.seek(SeekFrom::Start(0)).map_err(io)?;
        let mut head = [0u8; 12];
        input.read_exact(&mut head).map_err(|_| bad("короче заголовка"))?;
        if &head[0..4] != b"RIFF" || &head[8..12] != b"WAVE" {
            return Err(bad("это не wav"));
        }
        let mut format_seen = false;
        loop {
            let mut chunk = [0u8; 8];
            input.read_exact(&mut chunk).map_err(|_| bad("нет блока data"))?;
            let len = u64::from(u32::from_le_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]));
            if &chunk[0..4] == b"data" {
                if !format_seen {
                    return Err(bad("блок data раньше fmt"));
                }
                // ffmpeg, не сумевший вернуться к заголовку, оставляет длину 0xFFFFFFFF — берём, что есть в файле
                let left = len.min(size.saturating_sub(input.stream_position().map_err(io)?));
                return Ok(Wav { input, left, samples: left / 2 });
            }
            let mut skip = len + (len & 1);
            if &chunk[0..4] == b"fmt " {
                let mut fmt = [0u8; 16];
                if len < 16 || input.read_exact(&mut fmt).is_err() {
                    return Err(bad("короткий блок fmt"));
                }
                let channels = u16::from_le_bytes([fmt[2], fmt[3]]);
                let rate = u32::from_le_bytes([fmt[4], fmt[5], fmt[6], fmt[7]]);
                let bits = u16::from_le_bytes([fmt[14], fmt[15]]);
                if channels != 1 || rate != RATE || bits != 16 {
                    return Err(bad(&format!("{rate} Гц, каналов {channels}, {bits} бит")));
                }
                format_seen = true;
                skip -= 16;
            }
            input.seek(SeekFrom::Current(skip as i64)).map_err(io)?;
        }
    }

    /// Следующая порция не длиннее `CHUNK_SAMPLES`; пустая — звук кончился.
    fn next_chunk(&mut self) -> Result<Vec<f32>, String> {
        let want = (self.left as usize).min(CHUNK_SAMPLES * 2) & !1;
        let mut bytes = vec![0u8; want];
        self.input.read_exact(&mut bytes).map_err(|e| format!("вход не читается: {e}"))?;
        self.left = if want == 0 { 0 } else { self.left - want as u64 };
        Ok(bytes.chunks_exact(2).map(|b| f32::from(i16::from_le_bytes([b[0], b[1]])) / 32768.0).collect())
    }
}

struct Progress(Option<PathBuf>);

impl Progress {
    /// Ход не записался — расшифровка всё равно идёт.
    fn say(&self, fraction: Option<f64>, label: &str) {
        let Some(path) = &self.0 else { return };
        if let Ok(mut f) = OpenOptions::new().append(true).create(true).open(path) {
            let _ = writeln!(f, "{}", json!({"progress": fraction, "label": label}));
        }
    }
}

fn round3(x: f64) -> f64 {
    (x * 1000.0).round() / 1000.0
}

fn run(args: &Args) -> Result<(), String> {
    let started = Instant::now();
    let progress = Progress(args.progress.clone());
    progress.say(None, "Загружаю модель");
    let file = File::open(&args.audio).map_err(|e| format!("нет звука {}: {e}", args.audio.display()))?;
    let mut wav = Wav::open(BufReader::new(file))?;
    let duration = wav.samples as f64 / f64::from(RATE);
    let mut models = tinyasr::Models::load_file(&args.model, &args.vad)
        .map_err(|e| format!("модель {} не загрузилась: {e}", args.model.display()))?;
    let threads = args.threads.unwrap_or_else(|| {
        std::thread::available_parallelism().map_or(1, |n| n.get()).min(MAX_THREADS)
    });
    models.set_threads(threads.max(1));
    let load_seconds = started.elapsed().as_secs_f64();
    let mut session = tinyasr::Transcription::new(&models, &args.lang, tinyasr::DEFAULT_BEAM)?;
    let phrases: Vec<&str> = args.hotwords.iter().map(String::as_str).collect();
    session.set_context_phrases(&phrases, 0.0); // 0.0 — сила по умолчанию библиотеки

    let mut words: Vec<serde_json::Value> = Vec::new();
    let mut pieces = 0usize;
    let mut last_percent = None;
    loop {
        let chunk = wav.next_chunk()?;
        if chunk.is_empty() {
            session.finish();
        } else {
            session.push(&chunk);
        }
        while let Some(piece) = session.next() {
            pieces += 1;
            words.extend(piece.iter().map(|w| {
                json!({"w": w.text, "s": round3(f64::from(w.start)), "e": round3(f64::from(w.end))})
            }));
            let done = (f64::from(session.position()) / duration.max(1.0)).min(1.0);
            let percent = (done * 100.0) as u32;
            if last_percent != Some(percent) {
                progress.say(Some(done), &format!("Расшифровываю на Mac: {percent} %"));
                last_percent = Some(percent);
            }
        }
        if chunk.is_empty() {
            break;
        }
    }

    let result = json!({
        "model": "tinyasr",
        "words": words,
        "pieces": pieces,
        "duration": round3(duration),
        "load_seconds": round3(load_seconds),
        "wall_seconds": round3(started.elapsed().as_secs_f64()),
        "peak_bytes": peak_bytes(),
        "hotwords": phrases.len(),
    });
    let mut part = args.out.clone().into_os_string();
    part.push(".part");
    fs::write(&part, result.to_string())
        .and_then(|()| fs::rename(&part, &args.out))
        .map_err(|e| format!("итог не записался в {}: {e}", args.out.display()))?;
    progress.say(Some(1.0), "Расшифровка на Mac готова");
    Ok(())
}

fn main() -> ExitCode {
    let raw: Vec<String> = std::env::args().skip(1).collect();
    if raw == ["--version"] {
        println!("tinyasr-cli {}", env!("CARGO_PKG_VERSION"));
        return ExitCode::SUCCESS;
    }
    match parse(raw).and_then(|args| run(&args)) {
        Ok(()) => ExitCode::SUCCESS,
        Err(why) => {
            eprintln!("tinyasr-cli: {why}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    fn wav(rate: u32, channels: u16, data: &[i16]) -> Vec<u8> {
        let mut out = b"RIFF\0\0\0\0WAVEfmt ".to_vec();
        out.extend(16u32.to_le_bytes());
        out.extend(1u16.to_le_bytes());
        out.extend(channels.to_le_bytes());
        out.extend(rate.to_le_bytes());
        out.extend((rate * 2).to_le_bytes());
        out.extend(2u16.to_le_bytes());
        out.extend(16u16.to_le_bytes());
        out.extend(b"LIST\x03\0\0\0abc\0data");
        out.extend((data.len() as u32 * 2).to_le_bytes());
        out.extend(data.iter().flat_map(|s| s.to_le_bytes()));
        out
    }

    #[test]
    fn reads_wav_in_chunks() {
        let data = vec![16384i16; CHUNK_SAMPLES + 1];
        let mut got = Wav::open(Cursor::new(wav(RATE, 1, &data))).unwrap();
        assert_eq!(got.samples, data.len() as u64);
        assert_eq!(got.next_chunk().unwrap().len(), CHUNK_SAMPLES);
        assert_eq!(got.next_chunk().unwrap(), vec![0.5]);
        assert!(got.next_chunk().unwrap().is_empty());
    }

    #[test]
    fn rejects_other_formats() {
        for bytes in [wav(8000, 1, &[0]), wav(RATE, 2, &[0]), b"OggS\0\0\0\0\0\0\0\0".to_vec()] {
            assert!(Wav::open(Cursor::new(bytes)).is_err());
        }
    }

    #[test]
    fn parses_arguments() {
        let line = "--model m --vad v --lang ru --audio a --out o --hotword Claude --hotword Code";
        let args = parse(line.split(' ').map(String::from)).unwrap();
        assert_eq!(args.hotwords, ["Claude", "Code"]);
        assert_eq!(args.lang, "ru");
        assert!(parse(["--model".to_string()]).is_err());
        assert!(parse("--model m".split(' ').map(String::from)).unwrap_err().contains("--vad"));
    }
}
