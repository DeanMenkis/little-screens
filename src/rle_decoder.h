// rle_decoder.h — C++ port of tools/rle_codec.py for the ESP32 firmware.
//
// Decodes the RLEX clip format: 128x64 1-bpp frames packed as PackBits with
// XOR-delta inter-frames. Read tools/rle_codec.py at the top of the repo for
// the canonical wire-format spec — this file is intentionally a faithful port.
//
// Usage:
//   ClipDecoder clip;
//   if (!clip.open("/clip.bin")) { /* no cached clip */ }
//   else { clip.seekToStart(); while (clip.decodeNext()) { ... clip.frame() ... } }
//
// All decoding works against a single open LittleFS file handle. The decoder
// owns two 1024-byte buffers (the current frame + a scratch buffer for delta
// payloads). Memory cost is ~2 KB plus the index table.
#pragma once

#include <Arduino.h>
#include <LittleFS.h>

#ifndef CLIP_FRAME_BYTES
#define CLIP_FRAME_BYTES 1024   // 128 * 64 / 8
#endif

class ClipDecoder {
public:
  static constexpr uint8_t  VERSION     = 1;
  static constexpr size_t   HEADER_SIZE = 8;

  ClipDecoder() = default;
  ~ClipDecoder() { close(); }

  // Open the clip at `path` and validate the header. On success, leaves the
  // decoder positioned BEFORE frame 0 (call decodeNext() to render frame 0).
  // Returns false on bad magic / bad version / truncated / I/O error.
  bool open(const char* path) {
    close();
    file_ = LittleFS.open(path, "r");
    if (!file_) {
      Serial.printf("ClipDecoder: open(%s) failed\n", path);
      return false;
    }

    // Read 8-byte header.
    uint8_t hdr[HEADER_SIZE];
    if (file_.read(hdr, HEADER_SIZE) != HEADER_SIZE) {
      Serial.println("ClipDecoder: header truncated");
      close();
      return false;
    }
    if (hdr[0] != 'R' || hdr[1] != 'L' || hdr[2] != 'E' || hdr[3] != 'X') {
      Serial.println("ClipDecoder: bad magic");
      close();
      return false;
    }
    if (hdr[4] != VERSION) {
      Serial.printf("ClipDecoder: unsupported version %u\n", hdr[4]);
      close();
      return false;
    }
    kfInterval_ = hdr[5];
    frameCount_ = (uint16_t)hdr[6] | ((uint16_t)hdr[7] << 8);
    if (kfInterval_ == 0 || frameCount_ == 0) {
      Serial.println("ClipDecoder: empty / bad clip");
      close();
      return false;
    }

    indexStart_ = HEADER_SIZE;
    dataStart_  = HEADER_SIZE + 4UL * frameCount_;

    // Sanity-check that the index table is fully present.
    if ((size_t)file_.size() < dataStart_) {
      Serial.println("ClipDecoder: file truncated before data section");
      close();
      return false;
    }

    // Start in the "no frame decoded yet" state — current_ stays all zero so
    // the very first frame, which must be a keyframe by encoder rule, will
    // decode without depending on previous state.
    memset(current_, 0, CLIP_FRAME_BYTES);
    nextFrame_ = 0;
    ready_     = true;
    return true;
  }

  void close() {
    if (file_) file_.close();
    ready_      = false;
    frameCount_ = 0;
    kfInterval_ = 0;
    nextFrame_  = 0;
  }

  bool isOpen()        const { return ready_;       }
  uint16_t frameCount() const { return frameCount_; }
  uint8_t  kfInterval() const { return kfInterval_; }

  // The frame buffer most recently decoded by decodeNext / seek. Valid only
  // after at least one successful decode call.
  const uint8_t* frame() const { return current_; }

  // Index of the frame `frame()` currently holds, [0, frameCount).
  // Undefined before the first decode call.
  int frameIndex() const { return (int)nextFrame_ - 1; }

  // Position cursor so the next decodeNext() yields frame 0. Cheap — just
  // resets the counter; the actual decode happens on decodeNext().
  void seekToStart() { nextFrame_ = 0; memset(current_, 0, CLIP_FRAME_BYTES); }

  // Decode the next frame in sequence into `current_`. Wraps to 0 at the end.
  // Returns false on I/O error or malformed frame.
  bool decodeNext() {
    if (!ready_) return false;
    if (nextFrame_ >= frameCount_) {
      // End of clip — wrap back to the start.
      nextFrame_ = 0;
      memset(current_, 0, CLIP_FRAME_BYTES);
    }
    if (!decodeAt(nextFrame_)) return false;
    nextFrame_++;
    return true;
  }

  // Random access: decode frame `target` into `current_`. Walks from the
  // nearest keyframe <= target forward and chains deltas through to `target`.
  // After return, frameIndex() == target and the next decodeNext() yields
  // (target + 1).
  bool seek(int target) {
    if (!ready_) return false;
    if (target < 0 || target >= (int)frameCount_) return false;

    int kfIdx = (target / kfInterval_) * kfInterval_;
    // Reset chain — the first frame we decode at kfIdx MUST be a keyframe so
    // we don't need the previous frame, but zero current_ anyway for safety.
    memset(current_, 0, CLIP_FRAME_BYTES);
    for (int i = kfIdx; i <= target; i++) {
      if (!decodeAt((uint16_t)i)) return false;
    }
    nextFrame_ = (uint16_t)(target + 1);
    return true;
  }

private:
  // Decode the frame at index `idx` into current_. Reads its offset from the
  // index table, seeks to it, reads the 3-byte frame header, then the
  // PackBits-compressed payload. Keyframes overwrite current_; deltas XOR
  // into current_. Does NOT touch nextFrame_.
  bool decodeAt(uint16_t idx) {
    // Read 4-byte index entry.
    uint32_t offset = 0;
    if (!readUint32At(indexStart_ + 4UL * idx, &offset)) {
      Serial.printf("ClipDecoder: idx read fail at %u\n", idx);
      return false;
    }
    size_t framePos = dataStart_ + offset;

    // Read 3-byte frame header: type (1B), payload_len (2B LE).
    uint8_t fhdr[3];
    if (!file_.seek(framePos) || file_.read(fhdr, 3) != 3) {
      Serial.printf("ClipDecoder: hdr read fail at frame %u\n", idx);
      return false;
    }
    uint8_t  ftype       = fhdr[0];
    uint16_t payloadLen  = (uint16_t)fhdr[1] | ((uint16_t)fhdr[2] << 8);

    // Stream-decode PackBits straight from the file into either current_
    // (keyframe) or scratch_ (delta — then XOR'd in below).
    uint8_t* dst = (ftype == 0) ? current_ : scratch_;
    if (!packbitsDecodeStream(payloadLen, dst, CLIP_FRAME_BYTES)) {
      Serial.printf("ClipDecoder: packbits fail at frame %u\n", idx);
      return false;
    }

    if (ftype == 1) {
      // Delta: XOR scratch into current_.
      for (size_t i = 0; i < CLIP_FRAME_BYTES; i++) current_[i] ^= scratch_[i];
    } else if (ftype != 0) {
      Serial.printf("ClipDecoder: unknown frame type %u\n", ftype);
      return false;
    }
    return true;
  }

  // PackBits decoder that reads one byte at a time from the open file.
  // Decodes exactly `expectedOut` bytes into `out` and consumes exactly
  // `payloadLen` input bytes; mismatch is an error.
  bool packbitsDecodeStream(uint16_t payloadLen, uint8_t* out, size_t expectedOut) {
    size_t   written = 0;
    uint16_t consumed = 0;
    while (consumed < payloadLen) {
      uint8_t ctl;
      if (file_.read(&ctl, 1) != 1) return false;
      consumed++;
      int8_t sctl = (int8_t)ctl;
      if (sctl >= 0) {
        // Literal run: next (ctl + 1) bytes copy through.
        size_t count = (size_t)ctl + 1;
        if (written + count > expectedOut)         return false;
        if (consumed + count > payloadLen)         return false;
        int got = file_.read(out + written, count);
        if (got != (int)count) return false;
        written  += count;
        consumed += count;
      } else if (sctl != -128) {
        // Repeat run: next byte repeated (-sctl + 1) times. -128 is the no-op
        // case which our encoder never emits, so we treat it as an error.
        size_t count = (size_t)(-(int)sctl) + 1;
        uint8_t v;
        if (file_.read(&v, 1) != 1) return false;
        consumed++;
        if (written + count > expectedOut) return false;
        memset(out + written, v, count);
        written += count;
      } else {
        // -128 no-op — not expected from our encoder.
        return false;
      }
    }
    return written == expectedOut;
  }

  // Read a little-endian uint32 at `pos` without disturbing later reads more
  // than necessary. (Callers re-seek anyway.)
  bool readUint32At(size_t pos, uint32_t* out) {
    if (!file_.seek(pos)) return false;
    uint8_t b[4];
    if (file_.read(b, 4) != 4) return false;
    *out =  (uint32_t)b[0]
         | ((uint32_t)b[1] <<  8)
         | ((uint32_t)b[2] << 16)
         | ((uint32_t)b[3] << 24);
    return true;
  }

  File     file_;
  bool     ready_       = false;
  uint16_t frameCount_  = 0;
  uint8_t  kfInterval_  = 0;
  size_t   indexStart_  = 0;
  size_t   dataStart_   = 0;
  uint16_t nextFrame_   = 0;          // next index decodeNext() will produce
  uint8_t  current_[CLIP_FRAME_BYTES]; // last decoded frame, ready to blit
  uint8_t  scratch_[CLIP_FRAME_BYTES]; // PackBits delta payload before XOR
};
