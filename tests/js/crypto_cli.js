'use strict';
// Test helper: drives web/crypto.js from Python (one JSON request on stdin, one JSON response on stdout).
const fs = require('fs');
const path = require('path');
const DHC = require(path.join(__dirname, '..', '..', 'web', 'crypto.js'));
const req = JSON.parse(fs.readFileSync(0, 'utf8'));
const unhex = (s) => new Uint8Array(Buffer.from(s, 'hex'));
const hex = (u) => Buffer.from(u).toString('hex');

(async () => {
  let res;
  switch (req.cmd) {
    case 'encrypt': {   // {key, topic, plaintext, nonce?}
      const env = await DHC.encrypt(unhex(req.key), req.topic, unhex(req.plaintext), req.nonce ? unhex(req.nonce) : undefined);
      res = { envelope: hex(env) };
      break;
    }
    case 'decrypt': {   // {key, topic, envelope}
      try { res = { ok: true, plaintext: hex(await DHC.decrypt(unhex(req.key), req.topic, unhex(req.envelope))) }; }
      catch (e) { res = { ok: false, error: String(e.message) }; }
      break;
    }
    case 'lwt':
      res = { out: req.payloads.map((p) => DHC.isOfflineLwt(Buffer.from(p, 'utf8'))) };
      break;
    case 'pair_encode':
      res = { code: DHC.encodePairing({ host: req.host, user: req.user, pass: req.pass, root: req.root, wsport: req.wsport, wspath: req.wspath, key: unhex(req.key), devices: req.devices }) };
      break;
    case 'pair_decode':
      try { const p = DHC.decodePairing(req.code); res = { ok: true, host: p.host, user: p.user, pass: p.pass, root: p.root, wsport: p.wsport, wspath: p.wspath, key: hex(p.key), devices: p.devices }; }
      catch (e) { res = { ok: false, error: String(e.message) }; }
      break;
    case 'genkey':
      res = { key: hex(DHC.generateKey()) };
      break;
    default: throw new Error('unknown cmd ' + req.cmd);
  }
  process.stdout.write(JSON.stringify(res));
})().catch((e) => { console.error(e); process.exit(1); });
