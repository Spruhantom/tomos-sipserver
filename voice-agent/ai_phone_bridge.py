#!/usr/bin/env python3
"""TomOS AI phone line.

Asterisk hands a call's audio to this process over AudioSocket. The generated
dialplan answers the AI extension and runs

    AudioSocket(${UUID()},127.0.0.1:9092)

The bridge hears the caller, transcribes locally with faster-whisper, asks the
TomOS AI backend for a reply (Google Gemini by default, or any provider that
backend offers), speaks it with the local Piper endpoint and streams the result
back down the call. Recognised speech and speech synthesis stay on the machine;
only the question and answer text go to the chosen chat provider.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import struct
import time
import urllib.request
import wave

import numpy as np

LOGGER = logging.getLogger("tomos-ai-phone")

SAMPLE_RATE = 8000  # AudioSocket slin: 16-bit mono, 8 kHz
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 160 samples per frame

MSG_HANGUP = 0x00
MSG_UUID = 0x01
MSG_AUDIO = 0x10

SYSTEM_PROMPT = (
    "You are speaking on a telephone call. Answer in one or two short sentences, "
    "under 25 words in total, in plain spoken English. If you do not know something, "
    "say so briefly. Never use lists, markdown, emoji or symbols that cannot be read "
    "aloud."
)


def resample(samples: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    """Resample mono audio between sample rates by linear interpolation."""
    if source_rate == target_rate or samples.size == 0:
        return samples.astype(np.int16)
    target_count = max(1, int(round(samples.size * target_rate / source_rate)))
    source_positions = np.linspace(0, samples.size - 1, num=target_count)
    return np.interp(source_positions, np.arange(samples.size), samples).astype(np.int16)


def wav_to_samples(blob: bytes) -> tuple[np.ndarray, int]:
    with wave.open(io.BytesIO(blob), "rb") as handle:
        if handle.getnchannels() != 1 or handle.getsampwidth() != 2:
            raise ValueError("expected mono 16-bit PCM from the speech service")
        rate = handle.getframerate()
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2"), rate


def post_json(url: str, payload: dict, timeout: float) -> bytes:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


class AiLine:
    """The speech and language half: transcribe, ask the local model, speak."""

    def __init__(self, whisper_model: str, chat_url: str, provider: str, model: str,
                 tts_url: str, voice_id: str, greeting: str,
                 fallback_url: str = "http://127.0.0.1:8081/v1/chat/completions",
                 fallback_model: str = "gemma-3-1b-it-Q3_K_L.gguf",
                 http_timeout: float = 45.0, provider_timeout: float = 10.0,
                 whisper_threads: int = 4):
        from faster_whisper import WhisperModel

        self.chat_url = chat_url
        self.provider = provider
        self.chat_model = model
        self.fallback_url = fallback_url
        self.fallback_model = fallback_model
        self.provider_timeout = provider_timeout
        self.tts_url = tts_url
        self.voice_id = voice_id
        self.greeting = greeting
        self.http_timeout = http_timeout
        started = time.monotonic()
        self.model = WhisperModel(whisper_model, device="cpu", compute_type="int8",
                                  cpu_threads=whisper_threads)
        LOGGER.info("whisper '%s' ready in %.1fs", whisper_model, time.monotonic() - started)

    def transcribe(self, phone_audio: np.ndarray) -> str:
        audio = resample(phone_audio, SAMPLE_RATE, 16000).astype(np.float32) / 32768.0
        segments, _ = self.model.transcribe(
            audio, language="en", beam_size=1, vad_filter=True,
            condition_on_previous_text=False,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()

    def ask(self, question: str) -> str:
        """Answer with the chosen provider, or the local model if it fails.

        A rate limit, an outage or a retired model name must not leave the caller
        with an apology, so any primary failure falls back to llama.cpp on the
        same machine.
        """
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": question},
        ]
        started = time.monotonic()
        try:
            reply = self._ask_provider(messages)
        except Exception as error:
            LOGGER.warning("%s failed (%s); answering with the local model instead",
                           self.provider, error)
            reply = self._ask_local(messages)
        LOGGER.info("model replied in %.2fs", time.monotonic() - started)
        return reply

    def _ask_provider(self, messages: list[dict]) -> str:
        payload = {
            "provider": self.provider,
            "model": self.chat_model,
            "messages": messages,
            "temperature": 0.6,
        }
        body = json.loads(post_json(self.chat_url, payload, self.provider_timeout))
        return self._reply_text(body, f"the {self.provider} provider")

    def _ask_local(self, messages: list[dict]) -> str:
        payload = {
            "model": self.fallback_model,
            "messages": messages,
            "temperature": 0.6,
            "max_tokens": 80,
        }
        body = json.loads(post_json(self.fallback_url, payload, self.http_timeout))
        return self._reply_text(body, "the local model")

    @staticmethod
    def _reply_text(body: object, source: str) -> str:
        try:
            content = body["choices"][0]["message"]["content"]  # type: ignore[index]
        except (KeyError, IndexError, TypeError) as error:
            detail = body.get("detail") if isinstance(body, dict) else body
            raise RuntimeError(f"unexpected reply from {source}: {detail}") from error
        text = str(content).strip()
        if not text:
            raise RuntimeError(f"empty reply from {source}")
        return text

    def speak(self, text: str) -> np.ndarray:
        blob = post_json(self.tts_url, {"text": text, "voice_id": self.voice_id},
                         self.http_timeout)
        samples, rate = wav_to_samples(blob)
        return resample(samples, rate, SAMPLE_RATE)


async def send_audio(writer: asyncio.StreamWriter, samples: np.ndarray) -> None:
    """Stream audio back to Asterisk at real time, one 20 ms frame at a time."""
    for start in range(0, samples.size, FRAME_SAMPLES):
        chunk = samples[start:start + FRAME_SAMPLES]
        if chunk.size < FRAME_SAMPLES:
            chunk = np.pad(chunk, (0, FRAME_SAMPLES - chunk.size))
        payload = chunk.astype("<i2").tobytes()
        writer.write(struct.pack(">BH", MSG_AUDIO, len(payload)) + payload)
        await writer.drain()
        await asyncio.sleep(FRAME_MS / 1000)


class Session:
    """One call: greeting, then listen/answer turn by turn."""

    def __init__(self, line: AiLine, reader: asyncio.StreamReader,
                 writer: asyncio.StreamWriter, *, threshold: float, end_silence: float,
                 min_seconds: float, max_seconds: float):
        self.line = line
        self.reader = reader
        self.writer = writer
        self.threshold = threshold
        self.end_silence = end_silence
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        self.busy = False
        self.talking = False
        self.silence_seconds = 0.0
        self.captured_seconds = 0.0
        self.utterance: list[np.ndarray] = []

    async def run(self) -> None:
        # Start reading straight away. Waiting for the greeting to finish left the
        # greeting's own echo buffered in the socket, which came back as a phantom
        # first utterance once the read loop started.
        greeting = asyncio.create_task(self.greet())
        try:
            await self._read_frames()
        finally:
            greeting.cancel()

    async def _read_frames(self) -> None:
        while True:
            header = await self.reader.readexactly(3)
            message_type, length = struct.unpack(">BH", header)
            payload = await self.reader.readexactly(length) if length else b""
            if message_type == MSG_HANGUP:
                LOGGER.info("caller hung up")
                return
            if message_type == MSG_UUID:
                LOGGER.info("call %s connected", payload.hex())
                continue
            if message_type != MSG_AUDIO or self.busy:
                continue
            self.feed(np.frombuffer(payload, dtype="<i2"))

    async def greet(self) -> None:
        speech = await asyncio.get_running_loop().run_in_executor(None, self.line.speak,
                                                                self.line.greeting)
        self.busy = True
        try:
            await send_audio(self.writer, speech)
        finally:
            self.busy = False

    def feed(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        energy = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))
        duration = samples.size / SAMPLE_RATE
        if energy >= self.threshold:
            self.talking = True
            self.silence_seconds = 0.0
            self.captured_seconds += duration
            self.utterance.append(samples)
        elif self.talking:
            self.utterance.append(samples)
            self.silence_seconds += duration
            if self.silence_seconds >= self.end_silence:
                self.finish_utterance()
                return
        if self.captured_seconds >= self.max_seconds:
            self.finish_utterance()

    def finish_utterance(self) -> None:
        audio = (np.concatenate(self.utterance) if self.utterance
                 else np.zeros(0, dtype=np.int16))
        spoke_for = self.captured_seconds
        self.utterance = []
        self.talking = False
        self.silence_seconds = 0.0
        self.captured_seconds = 0.0
        if spoke_for < self.min_seconds:
            return
        self.busy = True
        asyncio.create_task(self.respond(audio))

    async def respond(self, audio: np.ndarray) -> None:
        loop = asyncio.get_running_loop()
        try:
            started = time.monotonic()
            heard = await loop.run_in_executor(None, self.line.transcribe, audio)
            if not heard:
                LOGGER.info("nothing intelligible heard (%.1fs of audio)", audio.size / SAMPLE_RATE)
                return
            transcribed_at = time.monotonic()
            LOGGER.info("heard (%.1fs): %s", transcribed_at - started, heard)
            reply = await loop.run_in_executor(None, self.line.ask, heard)
            if not reply:
                return
            LOGGER.info("replying (%.1fs): %s", time.monotonic() - transcribed_at, reply)
            speech = await loop.run_in_executor(None, self.line.speak, reply)
            LOGGER.info("speaking %.1fs of audio after %.1fs",
                        speech.size / SAMPLE_RATE, time.monotonic() - started)
            await send_audio(self.writer, speech)
        except Exception:
            LOGGER.exception("could not answer the caller")
            try:
                await send_audio(self.writer, await loop.run_in_executor(
                    None, self.line.speak, "Sorry, I could not reach my brain just now."))
            except Exception:
                LOGGER.exception("could not play the apology")
        finally:
            self.busy = False


def build_line(args: argparse.Namespace) -> AiLine:
    return AiLine(
        whisper_model=args.whisper_model, chat_url=args.chat_url, provider=args.provider,
        model=args.model, tts_url=args.tts_url, voice_id=args.voice_id,
        greeting=args.greeting, fallback_url=args.fallback_url,
        fallback_model=args.fallback_model, http_timeout=args.http_timeout,
        provider_timeout=args.provider_timeout, whisper_threads=args.whisper_threads,
    )


async def serve(args: argparse.Namespace) -> None:
    line = build_line(args)
    loop = asyncio.get_running_loop()
    # Warm every stage once: the first cold request to the speech recogniser, the
    # language model and the voice took several seconds, which a caller would hear
    # as a long silence after their first sentence.
    started = time.monotonic()
    await loop.run_in_executor(None, line.transcribe, np.zeros(SAMPLE_RATE, dtype=np.int16))
    try:
        # The chat provider is remote, so a warm-up failure must not stop the line
        # from answering; the caller only loses the first-turn head start.
        await loop.run_in_executor(None, line.ask, "Hello.")
    except Exception:
        LOGGER.warning("chat warm-up failed; the first reply may be slower", exc_info=True)
    greeting = await loop.run_in_executor(None, line.speak, line.greeting)
    LOGGER.info("pipeline warmed in %.1fs; greeting is %.1fs of audio",
                time.monotonic() - started, greeting.size / SAMPLE_RATE)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = Session(line, reader, writer, threshold=args.threshold,
                          end_silence=args.end_silence, min_seconds=args.min_seconds,
                          max_seconds=args.max_seconds)
        try:
            await session.run()
        except (asyncio.IncompleteReadError, ConnectionResetError):
            LOGGER.info("caller disconnected")
        except Exception:
            LOGGER.exception("session failed")
        finally:
            writer.close()

    host, port = args.listen.rsplit(":", 1)
    server = await asyncio.start_server(handle, host, int(port))
    LOGGER.info("AI phone bridge listening on %s", args.listen)
    async with server:
        await server.serve_forever()


def selftest(args: argparse.Namespace) -> int:
    """Run the whole pipeline on a WAV file: no phone call involved."""
    line = build_line(args)
    with open(args.selftest, "rb") as handle:
        samples, rate = wav_to_samples(handle.read())
    phone_audio = resample(samples, rate, SAMPLE_RATE)
    started = time.monotonic()
    heard = line.transcribe(phone_audio)
    transcribed = time.monotonic()
    reply = line.ask(heard)
    answered = time.monotonic()
    speech = line.speak(reply)
    spoken = time.monotonic()
    print(json.dumps({
        "transcript": heard,
        "reply": reply,
        "reply_seconds": round(speech.size / SAMPLE_RATE, 2),
        "timings": {"stt": round(transcribed - started, 2),
                    "llm": round(answered - transcribed, 2),
                    "tts": round(spoken - answered, 2)},
    }, indent=2))
    if args.selftest_out:
        with wave.open(args.selftest_out, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(SAMPLE_RATE)
            handle.writeframes(speech.astype("<i2").tobytes())
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", default="127.0.0.1:9092",
                        help="AudioSocket TCP address to listen on")
    parser.add_argument("--whisper-model", default="tiny.en")
    parser.add_argument("--whisper-threads", type=int, default=4)
    parser.add_argument("--chat-url", default="http://127.0.0.1:8000/api/chat",
                        help="TomOS AI backend chat endpoint")
    parser.add_argument("--provider", default="gemini",
                        help="chat provider: gemini, openai, ollama, lm-studio, llama.cpp")
    parser.add_argument("--model", default="gemini-flash-lite-latest")
    parser.add_argument("--provider-timeout", type=float, default=10.0,
                        help="seconds to wait for the provider before using the local model")
    parser.add_argument("--fallback-url", default="http://127.0.0.1:8081/v1/chat/completions",
                        help="local OpenAI-compatible endpoint used when the provider fails")
    parser.add_argument("--fallback-model", default="gemma-3-1b-it-Q3_K_L.gguf")
    parser.add_argument("--tts-url", default="http://127.0.0.1:8000/api/voice/piper/speak")
    parser.add_argument("--voice-id", default="en/en_GB/alan/medium/en_GB-alan-medium")
    parser.add_argument("--greeting",
                        default="Hello, you have reached the house A I. Ask me a question and "
                                "pause when you are finished.")
    parser.add_argument("--http-timeout", type=float, default=45.0)
    parser.add_argument("--threshold", type=float, default=600.0,
                        help="RMS energy above which a frame counts as speech")
    parser.add_argument("--end-silence", type=float, default=0.7,
                        help="seconds of silence that end an utterance")
    parser.add_argument("--min-seconds", type=float, default=0.4)
    parser.add_argument("--max-seconds", type=float, default=12.0)
    parser.add_argument("--selftest", metavar="WAV",
                        help="run the pipeline on a WAV file instead of serving calls")
    parser.add_argument("--selftest-out", default="",
                        help="where the selftest writes the spoken reply")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)-7s %(message)s")
    if args.selftest:
        return selftest(args)
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
