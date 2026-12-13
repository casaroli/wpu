//! A context's linear memory as host functions see it: in the broker (`wpu::Mem`,
//! direct DDR or the host port) or in a worker (its mapped slice, or requests to the
//! broker through the mailbox).

/// A pointer outside linear memory.
#[derive(Debug)]
pub struct Fault;

pub trait GuestMem {
    fn size(&self) -> u32;
    fn read(&mut self, addr: u32, n: usize) -> Result<Vec<u8>, Fault>;
    fn write(&mut self, addr: u32, data: &[u8]) -> Result<(), Fault>;
    fn put32(&mut self, addr: u32, v: u32) -> Result<(), Fault> {
        self.write(addr, &v.to_le_bytes())
    }
    fn put64(&mut self, addr: u32, v: u64) -> Result<(), Fault> {
        self.write(addr, &v.to_le_bytes())
    }
}

pub fn check(size: u32, addr: u32, n: usize) -> Result<(), Fault> {
    if addr as u64 + n as u64 > size as u64 { Err(Fault) } else { Ok(()) }
}
