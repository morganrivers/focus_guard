#!/usr/bin/env node
// Usage: tlock_encrypt.js <round> <pubkey_hex_G2_compressed_96B> <msg_hex>
// Stdout: ciphertext hex (U||V||W) for drand quicknet (bls-unchained-g1-rfc9380)
// Errors: written to stderr; exit code 1.

const path = require('path');
const ibePath = path.join(__dirname, 'node_modules', 'tlock-js', 'crypto', 'ibe.js');
const ibe = require(ibePath);
const { sha256 } = require(path.join(__dirname, 'node_modules', '@noble/hashes', 'sha256.js'));

const [,, roundArg, pkHex, msgHex] = process.argv;
if (!roundArg || !pkHex || !msgHex) {
  console.error('usage: tlock_encrypt.js <round> <pk_hex> <msg_hex>');
  process.exit(1);
}

const round = parseInt(roundArg, 10);
if (!Number.isFinite(round) || round < 1) {
  console.error('round must be a positive integer'); process.exit(1);
}

const pk = Buffer.from(pkHex, 'hex');
if (pk.length !== 96) { console.error('pk must be 96 bytes (G2 compressed)'); process.exit(1); }

const msg = Buffer.from(msgHex, 'hex');
if (msg.length === 0 || msg.length > 32) { console.error('msg must be 1..32 bytes'); process.exit(1); }

const idBuf = Buffer.alloc(8);
idBuf.writeBigUInt64BE(BigInt(round));
const id = sha256(idBuf);

ibe.encryptOnG2RFC9380(pk, id, msg).then(ct => {
  const body = Buffer.concat([Buffer.from(ct.U), Buffer.from(ct.V), Buffer.from(ct.W)]);
  process.stdout.write(body.toString('hex') + '\n');
}).catch(e => {
  console.error('encrypt error:', e.message || e);
  process.exit(1);
});
