-- Take up to ARGV[3] tokens from a shared token bucket.
-- KEYS[1] bucket   ARGV: rate per second, burst, wanted
-- Returns {granted, milliseconds until one more token exists}.
-- Redis' own clock is the only clock, so replicas with skewed clocks cannot mint tokens.
local rate, burst, want = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1e6
local saved = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens, at = tonumber(saved[1]) or burst, tonumber(saved[2]) or now
tokens = math.min(burst, tokens + math.max(0, now - at) * rate)
local grant = math.min(want, math.floor(tokens))
tokens = tokens - grant
redis.call('HSET', KEYS[1], 'tokens', string.format('%.17g', tokens), 'at', string.format('%.17g', now))
-- Forget a bucket only once it would be full again anyway.
redis.call('PEXPIRE', KEYS[1], math.ceil((burst / rate + 1) * 1000))
local wait = 0
if tokens < 1 then wait = math.ceil((1 - tokens) / rate * 1000) end
return {grant, wait}
