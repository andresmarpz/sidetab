use std::collections::HashMap;
use std::net::IpAddr;
use std::time::Instant;

struct Bucket {
    tokens: f64,
    last: Instant,
}

impl Bucket {
    fn full(capacity: f64, now: Instant) -> Self {
        Self {
            tokens: capacity,
            last: now,
        }
    }

    fn refill(&mut self, capacity: f64, rate: f64, now: Instant) {
        let elapsed = now.saturating_duration_since(self.last).as_secs_f64();
        self.tokens = (self.tokens + elapsed * rate).min(capacity);
        self.last = now;
    }
}

/// Two token buckets that gate handshakes from clients with an unknown key.
pub struct HandshakeLimiter {
    global: Bucket,
    per_ip: HashMap<IpAddr, Bucket>,
    global_capacity: f64,
    global_rate: f64,
    ip_capacity: f64,
    ip_rate: f64,
}

impl HandshakeLimiter {
    pub const GLOBAL_CAPACITY: f64 = 10.0;
    pub const GLOBAL_RATE: f64 = 2.0;
    pub const IP_CAPACITY: f64 = 5.0;
    pub const IP_RATE: f64 = 1.0;
    pub const MAX_TRACKED: usize = 256;

    pub fn new() -> Self {
        Self::with_limits(
            Self::GLOBAL_CAPACITY,
            Self::GLOBAL_RATE,
            Self::IP_CAPACITY,
            Self::IP_RATE,
        )
    }

    /// Large buckets for tests that open many handshakes from one address.
    pub fn relaxed() -> Self {
        Self::with_limits(1000.0, Self::GLOBAL_RATE, 1000.0, Self::IP_RATE)
    }

    pub fn with_limits(
        global_capacity: f64,
        global_rate: f64,
        ip_capacity: f64,
        ip_rate: f64,
    ) -> Self {
        let now = Instant::now();
        Self {
            global: Bucket::full(global_capacity, now),
            per_ip: HashMap::new(),
            global_capacity,
            global_rate,
            ip_capacity,
            ip_rate,
        }
    }

    /// `::ffff:a.b.c.d` and other IPv4-mapped IPv6 addresses count as their IPv4 address.
    pub fn normalize(ip: IpAddr) -> IpAddr {
        match ip {
            IpAddr::V6(v6) => v6.to_ipv4_mapped().map(IpAddr::V4).unwrap_or(ip),
            IpAddr::V4(_) => ip,
        }
    }

    pub fn allow(&mut self, ip: IpAddr, now: Instant) -> bool {
        let ip = Self::normalize(ip);

        if !self.per_ip.contains_key(&ip) && self.per_ip.len() >= Self::MAX_TRACKED {
            self.evict(now);
        }

        let (global_capacity, global_rate) = (self.global_capacity, self.global_rate);
        self.global.refill(global_capacity, global_rate, now);

        let ip_capacity = self.ip_capacity;
        let ip_rate = self.ip_rate;
        let entry = self
            .per_ip
            .entry(ip)
            .or_insert_with(|| Bucket::full(ip_capacity, now));
        entry.refill(ip_capacity, ip_rate, now);

        if self.global.tokens >= 1.0 && entry.tokens >= 1.0 {
            self.global.tokens -= 1.0;
            entry.tokens -= 1.0;
            true
        } else {
            false
        }
    }

    fn evict(&mut self, now: Instant) {
        let ip_capacity = self.ip_capacity;
        let ip_rate = self.ip_rate;
        // Drop entries that are back to full, then the least recently used one.
        self.per_ip.retain(|_, bucket| {
            let elapsed = now.saturating_duration_since(bucket.last).as_secs_f64();
            let tokens = (bucket.tokens + elapsed * ip_rate).min(ip_capacity);
            tokens < ip_capacity
        });
        if self.per_ip.len() < Self::MAX_TRACKED {
            return;
        }
        if let Some(oldest) = self
            .per_ip
            .iter()
            .min_by_key(|(_, bucket)| bucket.last)
            .map(|(ip, _)| *ip)
        {
            self.per_ip.remove(&oldest);
        }
    }
}

impl Default for HandshakeLimiter {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::{Ipv4Addr, Ipv6Addr};
    use std::time::Duration;

    fn ip(last: u8) -> IpAddr {
        IpAddr::V4(Ipv4Addr::new(192, 168, 1, last))
    }

    #[test]
    fn burst_takes_five_per_ip() {
        let mut limiter = HandshakeLimiter::new();
        let now = Instant::now();
        for _ in 0..5 {
            assert!(limiter.allow(ip(10), now));
        }
        assert!(!limiter.allow(ip(10), now));
    }

    #[test]
    fn global_bucket_caps_total_handshakes() {
        let mut limiter = HandshakeLimiter::new();
        let now = Instant::now();
        let mut allowed = 0;
        for i in 0..20u8 {
            if limiter.allow(ip(i), now) {
                allowed += 1;
            }
        }
        assert_eq!(allowed, 10);
    }

    #[test]
    fn buckets_refill_over_time() {
        let mut limiter = HandshakeLimiter::new();
        let now = Instant::now();
        for _ in 0..5 {
            assert!(limiter.allow(ip(10), now));
        }
        assert!(!limiter.allow(ip(10), now));
        assert!(limiter.allow(ip(10), now + Duration::from_secs(1)));
        assert!(!limiter.allow(ip(10), now + Duration::from_secs(1)));
    }

    #[test]
    fn per_ip_buckets_are_isolated() {
        let mut limiter = HandshakeLimiter::new();
        let now = Instant::now();
        for _ in 0..5 {
            assert!(limiter.allow(ip(1), now));
        }
        assert!(!limiter.allow(ip(1), now));
        assert!(limiter.allow(ip(2), now));
    }

    #[test]
    fn eviction_drops_full_entries_first_then_the_oldest() {
        let mut limiter = HandshakeLimiter::with_limits(10_000.0, 0.0, 5.0, 0.0);
        let mut now = Instant::now();
        for i in 0..HandshakeLimiter::MAX_TRACKED as u32 {
            let addr = IpAddr::V4(Ipv4Addr::from(i.to_be_bytes()));
            assert!(limiter.allow(addr, now));
            now += Duration::from_millis(1);
        }
        assert_eq!(limiter.per_ip.len(), HandshakeLimiter::MAX_TRACKED);
        // Refill is zero, so nothing is back to full and the oldest entry goes first.
        let oldest = IpAddr::V4(Ipv4Addr::from(0u32.to_be_bytes()));
        let fresh = IpAddr::V4(Ipv4Addr::new(203, 0, 113, 7));
        assert!(limiter.allow(fresh, now));
        assert_eq!(limiter.per_ip.len(), HandshakeLimiter::MAX_TRACKED);
        assert!(!limiter.per_ip.contains_key(&oldest));
        assert!(limiter.per_ip.contains_key(&fresh));
    }

    #[test]
    fn mapped_ipv6_addresses_share_the_ipv4_bucket() {
        let mut limiter = HandshakeLimiter::new();
        let now = Instant::now();
        let v4 = Ipv4Addr::new(10, 0, 0, 2);
        let mapped = IpAddr::V6(v4.to_ipv6_mapped());
        assert_eq!(HandshakeLimiter::normalize(mapped), IpAddr::V4(v4));
        assert_eq!(
            HandshakeLimiter::normalize(IpAddr::V6(Ipv6Addr::LOCALHOST)),
            IpAddr::V6(Ipv6Addr::LOCALHOST)
        );

        for _ in 0..3 {
            assert!(limiter.allow(IpAddr::V4(v4), now));
        }
        for _ in 0..2 {
            assert!(limiter.allow(mapped, now));
        }
        assert!(!limiter.allow(mapped, now));
    }
}
