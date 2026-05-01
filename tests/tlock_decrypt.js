#!/usr/bin/env node
// Test-only decrypt helper. Reverses tlock_encrypt.js for the offline
// crypto self-test: given a drand round signature (the BLS sig on G1) and a
// ciphertext produced by encryptOnG2RFC9380, recover the plaintext.
//
// Usage:
//   tlock_decrypt.js <sig_hex_G1_compressed_48B> <ct_hex> <msg_len_bytes>
// Stdout: plaintext hex

const path = require('path');

function resolveTlock() {
  const candidates = [
    path.join(__dirname, '..', 'node_modules', 'tlock-js', 'crypto', 'ibe.js'),
    path.join(__dirname, 'node_modules', 'tlock-js', 'crypto', 'ibe.js'),
    '/usr/local/lib/focus_guard/node_modules/tlock-js/crypto/ibe.js',
  ];
  for (const p of candidates) {
    try { return require(p); } catch (_) {}
  }
  console.error('tlock_decrypt.js: cannot locate tlock-js');
  process.exit(1);
}
const ibe = resolveTlock();

const [,, sigHex, ctHex, msgLenStr] = process.argv;
if (!sigHex || !ctHex || !msgLenStr) {
  console.error('usage: tlock_decrypt.js <sig_hex> <ct_hex> <msg_len_bytes>');
  process.exit(1);
}

const msgLen = parseInt(msgLenStr, 10);
if (!Number.isFinite(msgLen) || msgLen < 1 || msgLen > 32) {
  console.error('msg_len must be 1..32');
  process.exit(1);
}

const ct = Buffer.from(ctHex, 'hex');
const expected = 96 + 2 * msgLen;
if (ct.length !== expected) {
  console.error(`ct length ${ct.length} != expected ${expected}`);
  process.exit(1);
}

const ciphertext = {
  U: ct.subarray(0, 96),
  V: ct.subarray(96, 96 + msgLen),
  W: ct.subarray(96 + msgLen, 96 + 2 * msgLen),
};

const sig = Buffer.from(sigHex, 'hex');
if (sig.length !== 48) {
  console.error(`signature must be 48 bytes (G1 compressed), got ${sig.length}`);
  process.exit(1);
}

ibe.decryptOnG2(sig, ciphertext).then(msg => {
  process.stdout.write(Buffer.from(msg).toString('hex') + '\n');
}).catch(e => {
  console.error('decrypt error:', e.message || e);
  process.exit(1);
});
