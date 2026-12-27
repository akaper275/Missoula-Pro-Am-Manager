/* Shared exactly-once queue helpers for offline scoring pages. */
(function () {
    'use strict';

    var KEY = 'proam_heat_score_queue_v1';
    var OWNER_KEY = 'proam_active_queue_owner_v1';
    var LOCK_PREFIX = KEY + '_mutation_participant_v1:';
    var LOCK_NAME = KEY + '_mutation';
    var SCHEMA_VERSION = 2;
    var MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;
    var LOCK_WAIT_MS = 5000;
    var LOCK_LEASE_MS = 10000;
    var MAX_MUTATION_ATTEMPTS = 5;
    var TRANSPORT_FIELDS = {
        csrf_token: true,
        replay_token: true,
        payload_sha256: true,
        tournament_id: true,
        heat_id: true
    };

    function QueueError(code, message, httpStatus, data) {
        this.name = 'QueueError';
        this.code = code;
        this.message = message || code;
        this.httpStatus = httpStatus || 0;
        this.data = data || null;
    }
    QueueError.prototype = Object.create(Error.prototype);
    QueueError.prototype.constructor = QueueError;

    function uuid() {
        if (window.crypto && typeof window.crypto.randomUUID === 'function') {
            return window.crypto.randomUUID();
        }
        var bytes = new Uint8Array(16);
        if (window.crypto && typeof window.crypto.getRandomValues === 'function') {
            window.crypto.getRandomValues(bytes);
        } else {
            for (var i = 0; i < 16; i += 1) {
                bytes[i] = Math.floor(Math.random() * 256);
            }
        }
        bytes[6] = (bytes[6] & 15) | 64;
        bytes[8] = (bytes[8] & 63) | 128;
        var hex = Array.prototype.map.call(bytes, function (value) {
            return value.toString(16).padStart(2, '0');
        }).join('');
        return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16),
            hex.slice(16, 20), hex.slice(20)].join('-');
    }

    function readRaw() {
        try {
            var parsed = JSON.parse(localStorage.getItem(KEY) || '[]');
            return Array.isArray(parsed) ? parsed : [];
        } catch (_err) {
            return [];
        }
    }

    function ownerKey(owner) {
        return owner && owner.issuer_user_id && owner.issuer_role ?
            String(owner.issuer_user_id) + ':' + String(owner.issuer_role) : '';
    }

    function currentOwner() {
        var owner = ownerKey(window.ProAmCurrentUser);
        return owner && localStorage.getItem(OWNER_KEY) === owner ? owner : '';
    }

    function owns(entry) {
        return Boolean(currentOwner() && ownerKey(entry) === currentOwner());
    }

    function read() {
        return readRaw().filter(owns);
    }

    function writeRaw(queue) {
        localStorage.setItem(KEY, JSON.stringify(queue));
    }

    function wait(milliseconds) {
        return new Promise(function (resolve) {
            setTimeout(resolve, milliseconds);
        });
    }

    function storageParticipants() {
        var participants = [];
        var expired = [];
        for (var index = 0; index < localStorage.length; index += 1) {
            var key = localStorage.key(index);
            if (!key || key.indexOf(LOCK_PREFIX) !== 0) continue;
            try {
                var participant = JSON.parse(localStorage.getItem(key) || 'null');
                if (!participant || Number(participant.expires_at || 0) <= Date.now()) {
                    expired.push(key);
                } else {
                    participants.push(participant);
                }
            } catch (_error) {
                expired.push(key);
            }
        }
        expired.forEach(function (key) { localStorage.removeItem(key); });
        return participants;
    }

    async function withStorageTicketLock(callback) {
        var owner = uuid();
        var participantKey = LOCK_PREFIX + owner;
        var deadline = Date.now() + LOCK_WAIT_MS;
        localStorage.setItem(participantKey, JSON.stringify({
            owner: owner,
            choosing: true,
            ticket: 0,
            expires_at: Date.now() + LOCK_LEASE_MS
        }));
        var ticket = storageParticipants().reduce(function (highest, participant) {
            return Math.max(highest, Number(participant.ticket || 0));
        }, 0) + 1;
        localStorage.setItem(participantKey, JSON.stringify({
            owner: owner,
            choosing: false,
            ticket: ticket,
            expires_at: Date.now() + LOCK_LEASE_MS
        }));
        try {
            while (Date.now() < deadline) {
                var blocked = storageParticipants().some(function (participant) {
                    if (participant.owner === owner) return false;
                    if (participant.choosing) return true;
                    var otherTicket = Number(participant.ticket || 0);
                    return otherTicket < ticket ||
                        (otherTicket === ticket && String(participant.owner) < owner);
                });
                if (!blocked) return await callback();
                await wait(20 + Math.floor(Math.random() * 30));
            }
            throw new QueueError(
                'queue_lock_timeout',
                'Another tab is updating the offline queue. Try again.'
            );
        } finally {
            localStorage.removeItem(participantKey);
        }
    }

    function withQueueLock(callback) {
        if (navigator.locks && typeof navigator.locks.request === 'function') {
            return navigator.locks.request(
                LOCK_NAME,
                {mode: 'exclusive'},
                callback
            );
        }
        return withStorageTicketLock(callback);
    }

    function entryKey(entry, index) {
        if (entry && entry.request_id) return 'request:' + String(entry.request_id);
        return [
            'legacy',
            String((entry && entry.url) || ''),
            String((entry && entry.heat_id) || ''),
            String((entry && (entry.queued_at || entry.saved_at)) || ''),
            String(index || 0)
        ].join(':');
    }

    function normalizeQueue(queue) {
        var normalized = [];
        var positions = {};
        (Array.isArray(queue) ? queue : []).forEach(function (entry, index) {
            var key = entryKey(entry, index);
            if (Object.prototype.hasOwnProperty.call(positions, key)) {
                normalized[positions[key]] = entry;
            } else {
                positions[key] = normalized.length;
                normalized.push(entry);
            }
        });
        return normalized;
    }

    function sameEntry(left, right) {
        return JSON.stringify(left) === JSON.stringify(right);
    }

    function containsExpected(queue, expected) {
        return expected.every(function (entry, index) {
            var key = entryKey(entry, index);
            return queue.some(function (candidate, candidateIndex) {
                return entryKey(candidate, candidateIndex) === key &&
                    sameEntry(candidate, entry);
            });
        });
    }

    async function mutateQueue(mutator, verifier) {
        return withQueueLock(async function () {
            for (var attempt = 0; attempt < MAX_MUTATION_ATTEMPTS; attempt += 1) {
                var owner = currentOwner();
                if (!owner) throw new QueueError('issuer_mismatch',
                    'Sign in as the score owner before opening the offline queue.');
                var allEntries = readRaw();
                var retained = allEntries.filter(function (entry) { return !owns(entry); });
                var next = normalizeQueue(mutator(allEntries.filter(owns)));
                if (currentOwner() !== owner || next.some(function (entry) { return !owns(entry); })) {
                    throw new QueueError('issuer_mismatch', 'Queued scores belong to another account.');
                }
                writeRaw(retained.concat(next));
                var committed = read();
                if (containsExpected(committed, next) && verifier(committed, next)) {
                    return committed;
                }
                await wait(0);
            }
            throw new QueueError(
                'queue_write_conflict',
                'Another tab changed the offline queue before this update was verified.'
            );
        });
    }

    function canonicalPairs(payload, tournamentId, heatId) {
        var pairs = [];
        Object.keys(payload || {}).forEach(function (key) {
            if (TRANSPORT_FIELDS[key]) return;
            var value = payload[key];
            if (Array.isArray(value)) {
                value.forEach(function (item) {
                    pairs.push([String(key), String(item || '')]);
                });
            } else {
                pairs.push([String(key), String(value || '')]);
            }
        });
        pairs.push(['heat_id', String(Number(heatId))]);
        pairs.push(['tournament_id', String(Number(tournamentId))]);
        pairs.sort(function (left, right) {
            if (left[0] < right[0]) return -1;
            if (left[0] > right[0]) return 1;
            if (left[1] < right[1]) return -1;
            if (left[1] > right[1]) return 1;
            return 0;
        });
        return pairs;
    }

    var SHA256_K = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
        0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
        0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
        0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
        0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
        0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
        0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
    ];

    function utf8Bytes(str) {
        if (typeof TextEncoder === 'function') {
            return new TextEncoder().encode(String(str));
        }
        var s = String(str);
        var out = [];
        for (var i = 0; i < s.length; i += 1) {
            var c = s.charCodeAt(i);
            if (c < 0x80) {
                out.push(c);
            } else if (c < 0x800) {
                out.push(0xc0 | (c >> 6), 0x80 | (c & 0x3f));
            } else if (c >= 0xd800 && c <= 0xdbff && i + 1 < s.length) {
                var c2 = s.charCodeAt(i + 1);
                if (c2 >= 0xdc00 && c2 <= 0xdfff) {
                    var cp = 0x10000 + ((c - 0xd800) << 10) + (c2 - 0xdc00);
                    out.push(
                        0xf0 | (cp >> 18),
                        0x80 | ((cp >> 12) & 0x3f),
                        0x80 | ((cp >> 6) & 0x3f),
                        0x80 | (cp & 0x3f)
                    );
                    i += 1;
                    continue;
                }
                out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 0x3f), 0x80 | (c & 0x3f));
            } else {
                out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 0x3f), 0x80 | (c & 0x3f));
            }
        }
        return new Uint8Array(out);
    }

    function rotr(value, bits) {
        return (value >>> bits) | (value << (32 - bits));
    }

    function sha256PureJs(bytes) {
        var len = bytes.length;
        var bitLenHi = Math.floor((len * 8) / 0x100000000);
        var bitLenLo = (len * 8) >>> 0;
        var paddedLen = Math.ceil((len + 9) / 64) * 64;
        var padded = new Array(paddedLen);
        var idx;
        for (idx = 0; idx < paddedLen; idx += 1) {
            padded[idx] = idx < len ? (bytes[idx] & 0xff) : 0;
        }
        padded[len] = 0x80;
        padded[paddedLen - 8] = (bitLenHi >>> 24) & 0xff;
        padded[paddedLen - 7] = (bitLenHi >>> 16) & 0xff;
        padded[paddedLen - 6] = (bitLenHi >>> 8) & 0xff;
        padded[paddedLen - 5] = bitLenHi & 0xff;
        padded[paddedLen - 4] = (bitLenLo >>> 24) & 0xff;
        padded[paddedLen - 3] = (bitLenLo >>> 16) & 0xff;
        padded[paddedLen - 2] = (bitLenLo >>> 8) & 0xff;
        padded[paddedLen - 1] = bitLenLo & 0xff;

        var h0 = 0x6a09e667;
        var h1 = 0xbb67ae85;
        var h2 = 0x3c6ef372;
        var h3 = 0xa54ff53a;
        var h4 = 0x510e527f;
        var h5 = 0x9b05688c;
        var h6 = 0x1f83d9ab;
        var h7 = 0x5be0cd19;
        var w = new Array(64);

        for (var offset = 0; offset < paddedLen; offset += 64) {
            for (var i = 0; i < 16; i += 1) {
                var p = offset + i * 4;
                w[i] = ((padded[p] << 24) | (padded[p + 1] << 16) | (padded[p + 2] << 8) | padded[p + 3]) | 0;
            }
            for (var j = 16; j < 64; j += 1) {
                var s0 = rotr(w[j - 15], 7) ^ rotr(w[j - 15], 18) ^ (w[j - 15] >>> 3);
                var s1 = rotr(w[j - 2], 17) ^ rotr(w[j - 2], 19) ^ (w[j - 2] >>> 10);
                w[j] = (w[j - 16] + s0 + w[j - 7] + s1) | 0;
            }
            var a = h0;
            var b = h1;
            var c = h2;
            var d = h3;
            var e = h4;
            var f = h5;
            var g = h6;
            var h = h7;
            for (var r = 0; r < 64; r += 1) {
                var S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
                var ch = (e & f) ^ ((~e) & g);
                var temp1 = (h + S1 + ch + SHA256_K[r] + w[r]) | 0;
                var S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
                var maj = (a & b) ^ (a & c) ^ (b & c);
                var temp2 = (S0 + maj) | 0;
                h = g;
                g = f;
                f = e;
                e = (d + temp1) | 0;
                d = c;
                c = b;
                b = a;
                a = (temp1 + temp2) | 0;
            }
            h0 = (h0 + a) | 0;
            h1 = (h1 + b) | 0;
            h2 = (h2 + c) | 0;
            h3 = (h3 + d) | 0;
            h4 = (h4 + e) | 0;
            h5 = (h5 + f) | 0;
            h6 = (h6 + g) | 0;
            h7 = (h7 + h) | 0;
        }

        return [h0, h1, h2, h3, h4, h5, h6, h7].map(function (word) {
            return (word >>> 0).toString(16).padStart(8, '0');
        }).join('');
    }

    async function sha256(value) {
        var encoded = utf8Bytes(value);
        if (window.crypto && window.crypto.subtle && typeof window.crypto.subtle.digest === 'function') {
            try {
                var digest = await window.crypto.subtle.digest('SHA-256', encoded);
                return Array.prototype.map.call(new Uint8Array(digest), function (byte) {
                    return byte.toString(16).padStart(2, '0');
                }).join('');
            } catch (_err) {
                // Fall through to pure-JS SHA-256 on non-HTTPS / restricted contexts.
            }
        }
        return sha256PureJs(encoded);
    }

    async function payloadFingerprint(payload, tournamentId, heatId) {
        return sha256(JSON.stringify(canonicalPairs(payload, tournamentId, heatId)));
    }

    async function prepareEntry(entry, context) {
        var prepared = Object.assign({}, entry || {});
        var sourcePayload = Object.assign({}, prepared.payload || {});
        prepared.schema_version = SCHEMA_VERSION;
        // A cached offline page contains the request ID minted when the package
        // was prepared. Treat that hidden value as a no-JS fallback only: each
        // new JS submission is a new action. A queued retry already carries
        // request_id on the entry itself and therefore preserves its receipt
        // identity across reconnects and lost responses.
        prepared.request_id = prepared.request_id || uuid();
        prepared.tournament_id = Number(
            prepared.tournament_id || sourcePayload.tournament_id || context.tournament_id
        );
        prepared.heat_id = Number(prepared.heat_id || sourcePayload.heat_id || 0);
        prepared.issuer_user_id = Number(
            prepared.issuer_user_id || sourcePayload.issuer_user_id || context.issuer_user_id
        );
        prepared.issuer_role = prepared.issuer_role || sourcePayload.issuer_role ||
            context.issuer_role;
        prepared.schedule_fingerprint = prepared.schedule_fingerprint ||
            sourcePayload.schedule_fingerprint || context.schedule_fingerprint;
        prepared.application_build = prepared.application_build ||
            sourcePayload.application_build || context.application_build;
        prepared.queued_at = prepared.queued_at || sourcePayload.queued_at ||
            new Date().toISOString();
        prepared.payload = sourcePayload;
        prepared.payload.request_id = prepared.request_id;
        prepared.payload.tournament_id = String(prepared.tournament_id);
        prepared.payload.heat_id = String(prepared.heat_id);
        prepared.payload.issuer_user_id = String(prepared.issuer_user_id);
        prepared.payload.issuer_role = prepared.issuer_role;
        prepared.payload.schedule_fingerprint = prepared.schedule_fingerprint;
        prepared.payload.application_build = prepared.application_build;
        prepared.payload.queued_at = prepared.queued_at;
        prepared.payload_sha256 = await payloadFingerprint(
            prepared.payload,
            prepared.tournament_id,
            prepared.heat_id
        );
        prepared.payload.payload_sha256 = prepared.payload_sha256;
        return prepared;
    }

    function upsert(entry) {
        if (!owns(entry)) return Promise.reject(new QueueError('issuer_mismatch',
            'Queued scores belong to another account.'));
        return mutateQueue(function (queue) {
            queue = queue.filter(function (item) {
                return String(item.request_id || '') !== String(entry.request_id || '');
            });
            queue.push(entry);
            return queue;
        }, function (committed) {
            return committed.some(function (item) {
                return String(item.request_id || '') === String(entry.request_id || '') &&
                    sameEntry(item, entry);
            });
        });
    }

    function remove(url, heatId) {
        return mutateQueue(function (queue) {
            return queue.filter(function (item) {
                return !(
                    String(item.url || '') === String(url || '') &&
                    Number(item.heat_id || 0) === Number(heatId || 0)
                );
            });
        }, function (committed) {
            return !committed.some(function (item) {
                return String(item.url || '') === String(url || '') &&
                    Number(item.heat_id || 0) === Number(heatId || 0);
            });
        });
    }

    function removeByRequestId(requestId) {
        return mutateQueue(function (queue) {
            return queue.filter(function (item) {
                return String(item.request_id || '') !== String(requestId || '');
            });
        }, function (committed) {
            return !committed.some(function (item) {
                return String(item.request_id || '') === String(requestId || '');
            });
        });
    }

    function removeTournament(tournamentId) {
        return mutateQueue(function (queue) {
            return queue.filter(function (item) {
                return Number(item.tournament_id || 0) !== Number(tournamentId || 0);
            });
        }, function (committed) {
            return !committed.some(function (item) {
                return Number(item.tournament_id || 0) === Number(tournamentId || 0);
            });
        });
    }

    function merge(entries) {
        if ((entries || []).some(function (entry) { return !owns(entry); })) {
            return Promise.reject(new QueueError('issuer_mismatch',
                'Import scores only while signed in as their original owner.'));
        }
        return mutateQueue(function (queue) {
            var known = {};
            queue.forEach(function (item, index) {
                known[entryKey(item, index)] = true;
            });
            (Array.isArray(entries) ? entries : []).forEach(function (entry, index) {
                var key = entryKey(entry, index);
                if (!known[key]) {
                    known[key] = true;
                    queue.push(entry);
                }
            });
            return queue;
        }, function (committed) {
            return (Array.isArray(entries) ? entries : []).every(function (entry, index) {
                var key = entryKey(entry, index);
                return committed.some(function (candidate, candidateIndex) {
                    return entryKey(candidate, candidateIndex) === key;
                });
            });
        });
    }

    function find(url, heatId) {
        return read().find(function (item) {
            return String(item.url || '') === String(url || '') &&
                Number(item.heat_id || 0) === Number(heatId || 0);
        });
    }

    function findByRequestId(requestId) {
        return read().find(function (item) {
            return String(item.request_id || '') === String(requestId || '');
        });
    }

    function byTournament(tournamentId) {
        return read().filter(function (item) {
            return Number(item.tournament_id || 0) === Number(tournamentId || 0);
        });
    }

    function ageState(entry, now) {
        var queuedAt = Date.parse(entry.queued_at || '');
        if (!Number.isFinite(queuedAt)) return 'queued_at_invalid';
        if ((now || Date.now()) - queuedAt > MAX_AGE_MS) {
            return 'manual_reconciliation_required';
        }
        return 'ready';
    }

    function bindingState(entry, context) {
        if (!entry.issuer_user_id || !entry.issuer_role || !entry.schedule_fingerprint) {
            return 'legacy_unbound';
        }
        if (Number(entry.tournament_id) !== Number(context.tournament_id)) {
            return 'tournament_mismatch';
        }
        if (Number(entry.issuer_user_id) !== Number(context.issuer_user_id)) {
            return 'issuer_mismatch';
        }
        if (String(entry.issuer_role) !== String(context.issuer_role)) {
            return 'role_mismatch';
        }
        if (String(entry.schedule_fingerprint) !== String(context.schedule_fingerprint)) {
            return 'stale_manifest';
        }
        return 'ready';
    }

    function verifyReceipt(entry, receipt) {
        return Boolean(
            receipt && receipt.accepted === true &&
            String(receipt.request_id || '') === String(entry.request_id || '') &&
            Number(receipt.tournament_id || 0) === Number(entry.tournament_id || 0) &&
            Number(receipt.heat_id || 0) === Number(entry.heat_id || 0) &&
            Number(receipt.issuing_user_id || 0) === Number(entry.issuer_user_id || 0) &&
            String(receipt.payload_sha256 || '') === String(entry.payload_sha256 || '')
        );
    }

    async function removeVerified(entry, receipt) {
        if (!verifyReceipt(entry, receipt)) {
            throw new QueueError(
                'receipt_mismatch',
                'The server receipt does not match this queued score.'
            );
        }
        return removeByRequestId(entry.request_id);
    }

    function responseCode(data, fallback) {
        return data && data.error && data.error.code ? data.error.code : fallback;
    }

    async function verifiedJson(response, entry) {
        if (response.redirected) {
            throw new QueueError(
                'session_required',
                'Sign in as the queue issuer before syncing.',
                response.status
            );
        }
        var contentType = response.headers.get('Content-Type') || '';
        if (contentType.toLowerCase().indexOf('application/json') === -1) {
            throw new QueueError(
                'unexpected_response',
                'The server returned HTML instead of a score receipt.',
                response.status
            );
        }
        var data;
        try {
            data = await response.json();
        } catch (_error) {
            throw new QueueError(
                'invalid_json',
                'The server response was not valid JSON.',
                response.status
            );
        }
        if (!response.ok || !data.ok) {
            throw new QueueError(
                responseCode(data, 'server_rejected_' + response.status),
                data.message || 'The server rejected this queued score.',
                response.status,
                data
            );
        }
        if (!verifyReceipt(entry, data.receipt)) {
            throw new QueueError(
                'receipt_mismatch',
                'The server accepted a different score request.',
                response.status,
                data
            );
        }
        return data;
    }

    function formBody(payload) {
        var body = new FormData();
        Object.keys(payload || {}).forEach(function (key) {
            body.append(key, payload[key]);
        });
        return body;
    }

    async function post(url, payload) {
        return fetch(url, {
            method: 'POST',
            body: formBody(payload),
            headers: {
                'Accept': 'application/json',
                'X-Requested-With': 'XMLHttpRequest'
            },
            credentials: 'same-origin',
            redirect: 'follow'
        });
    }

    async function renewReplayToken(entry, context) {
        if (bindingState(entry, context) !== 'ready') {
            throw new QueueError(
                'authorization_denied',
                'Only the original authorized user can renew replay authority.'
            );
        }
        var response = await fetch('/scoring/api/replay-token', {
            headers: {'Accept': 'application/json'},
            credentials: 'same-origin'
        });
        if (response.redirected ||
                (response.headers.get('Content-Type') || '').indexOf('application/json') === -1) {
            throw new QueueError('session_required', 'Sign in before syncing.', response.status);
        }
        var data = await response.json();
        if (!response.ok || !data.ok ||
                Number(data.issuer_user_id) !== Number(entry.issuer_user_id) ||
                String(data.issuer_role) !== String(entry.issuer_role)) {
            throw new QueueError(
                responseCode(data, 'authorization_denied'),
                data.message || 'Replay authority could not be renewed.',
                response.status,
                data
            );
        }
        entry.payload.replay_token = data.replay_token;
        await upsert(entry);
        return entry;
    }

    async function replay(entry, context) {
        if (!entry.payload.replay_token) await renewReplayToken(entry, context);
        var response = await post('/scoring/api/replay', entry.payload);
        try {
            return await verifiedJson(response, entry);
        } catch (error) {
            if (error.code !== 'replay_token_expired' &&
                    error.code !== 'replay_token_required') throw error;
            await renewReplayToken(entry, context);
            response = await post('/scoring/api/replay', entry.payload);
            return verifiedJson(response, entry);
        }
    }

    async function syncEntry(rawEntry, context) {
        var age = ageState(rawEntry);
        if (age !== 'ready') {
            throw new QueueError(age, 'This queued score requires manual reconciliation.');
        }
        var binding = bindingState(rawEntry, context);
        if (binding !== 'ready') {
            throw new QueueError(binding, 'This queued score cannot sync in the current context.');
        }
        var entry = await prepareEntry(rawEntry, context);
        await upsert(entry);
        var response = await post(entry.url, entry.payload);
        try {
            return {entry: entry, data: await verifiedJson(response, entry)};
        } catch (error) {
            if (error.code !== 'csrf_expired') throw error;
            return {entry: entry, data: await replay(entry, context)};
        }
    }

    window.ProAmOfflineQueue = {
        key: KEY,
        schemaVersion: SCHEMA_VERSION,
        maxAgeMs: MAX_AGE_MS,
        read: read,
        upsert: upsert,
        merge: merge,
        remove: remove,
        removeByRequestId: removeByRequestId,
        removeTournament: removeTournament,
        removeVerified: removeVerified,
        find: find,
        findByRequestId: findByRequestId,
        byTournament: byTournament,
        ageState: ageState,
        bindingState: bindingState,
        prepareEntry: prepareEntry,
        payloadFingerprint: payloadFingerprint,
        sha256: sha256,
        verifyReceipt: verifyReceipt,
        mutateQueue: mutateQueue,
        syncEntry: syncEntry,
        QueueError: QueueError
    };
}());
