-- key原子递增1，并判断是否超过limit

local key = KEYS[1]
local limit = tonumber(ARGV[1])
local expire_time = tonumber(ARGV[2])

local current = redis.call("INCR", key)

if current == 1 then
    redis.call("EXPIRE", key, expire_time)
end

if current > limit then
    return 0
end

return 1