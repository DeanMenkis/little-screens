'use strict';
// Test helper: drives web/oled.js from Python. Reads one JSON request on stdin,
// writes one JSON response on stdout. Binary data is hex or file paths.
const fs = require('fs');
const path = require('path');
const OLED = require(path.join(__dirname, '..', '..', 'web', 'oled.js'));

const req = JSON.parse(fs.readFileSync(0, 'utf8'));
const hex = (u8) => Buffer.from(u8).toString('hex');
const unhex = (s) => new Uint8Array(Buffer.from(s, 'hex'));
let res;

switch (req.cmd) {
  case 'encode': {   // {frames:[hex...], kf?}
    const frames = req.frames.map(unhex);
    res = { rlex: hex(OLED.encodeClip(frames, req.kf)) };
    break;
  }
  case 'packbits':
    res = { out: hex(OLED.packbitsEncode(unhex(req.data))) };
    break;
  case 'dhg1': {     // {ts, fps, from, frames:[hex]}
    const rlex = OLED.encodeClip(req.frames.map(unhex));
    res = { packet: hex(OLED.packDHG1(req.ts, req.fps, req.from, rlex)) };
    break;
  }
  case 'pyround':
    res = { out: OLED.pyRound(req.x) };
    break;
  case 'sanitize':
    res = { out: req.inputs.map((s) => OLED.sanitizeText(s)) };
    break;
  case 'msg':
    res = { out: OLED.msgPayload(req.ts, req.from, req.text) };
    break;
  case 'mode':
    res = { out: OLED.modePayload(req.ts, req.mode) };
    break;
  case 'convert': {  // {raw: path of concatenated RGBA, width, height, count, delays, options, out: path}
    const buf = fs.readFileSync(req.raw);
    const sz = req.width * req.height * 4;
    const frames = [];
    for (let i = 0; i < req.count; i++) {
      frames.push({ width: req.width, height: req.height, data: new Uint8ClampedArray(buf.buffer, buf.byteOffset + i * sz, sz) });
    }
    const r = OLED.convertFrames(frames, req.delays, req.options || {});
    const rlex = OLED.encodeClip(r.frames);
    res = { fps: r.fps, threshold: r.threshold, frames: r.frames.map(hex), count: r.frames.length };
    if (req.out) {
      fs.writeFileSync(req.out, OLED.packDHG1(req.ts, r.fps, req.from || '', rlex));
      res.bytes = rlex.length;
    }
    break;
  }
  default:
    throw new Error('unknown cmd ' + req.cmd);
}
process.stdout.write(JSON.stringify(res));
