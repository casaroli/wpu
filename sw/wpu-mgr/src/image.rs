//! Converted images (`.wpu`), as `sw/wpu/image.py` writes them (`Image.to_bytes`).
//! The converter stays in Python and runs offline; the native manager only loads.

use crate::regs::image::*;

#[derive(Debug, Clone)]
pub struct FuncType {
    pub params: Vec<u8>,
    pub results: Vec<u8>,
}

#[derive(Debug, Clone)]
pub struct Func {
    pub wasm_index: u32,
    pub entry_pc: u32,
    pub type_id: u16,
}

#[derive(Debug, Clone)]
pub struct Import {
    pub wasm_index: u32,
    pub type_id: u16,
    pub stub_pc: u32,
    pub module: String,
    pub name: String,
}

#[derive(Debug, Clone)]
pub struct Global {
    pub init: u64,
}

#[derive(Debug, Clone)]
pub struct Export {
    pub name: String,
    pub kind: u8,
    pub index: u32,
}

/// A WASI 0.2 program (R3): the program module of a component.
#[derive(Debug, Clone)]
pub struct Component {
    /// the export that is wasi:cli/run; empty: another program of a composition
    pub run: String,
    /// its cabi_realloc's index, if it has one: (i32, i32, i32, i32) -> i32
    pub realloc: Option<u32>,
}

#[derive(Debug, Clone, Default)]
pub struct Image {
    /// FLAG_FLOAT_UNIT: it has float instructions
    pub flags: u16,
    pub code: Vec<u8>,
    pub types: Vec<FuncType>,
    pub funcs: Vec<Func>,
    pub imports: Vec<Import>,
    pub table_size: Option<u32>,
    pub table_max: Option<u32>,
    /// active element segments: (offset, [(entry pc, type id)])
    pub elems: Vec<(u32, Vec<(u32, u16)>)>,
    /// (min pages, max pages)
    pub memory: Option<(u32, Option<u32>)>,
    pub globals: Vec<Global>,
    /// active data segments: (offset, bytes)
    pub data: Vec<(u32, Vec<u8>)>,
    /// every data segment by Wasm index, for memory.init (active ones empty; D-068)
    pub segs: Vec<Vec<u8>>,
    /// every element segment by Wasm index, for table.init (active ones empty; D-068)
    pub esegs: Vec<Vec<(u32, u16)>>,
    pub exports: Vec<Export>,
    pub start: Option<u32>,
    pub component: Option<Component>,
}

/// Mask of a value of type `t` in a 64-bit slot.
pub fn vmask(t: u8) -> u64 {
    if t == I32 || t == F32 { 0xFFFF_FFFF } else { u64::MAX }
}

struct Rd<'a> {
    b: &'a [u8],
    pos: usize,
}

impl<'a> Rd<'a> {
    fn raw(&mut self, n: usize) -> Result<&'a [u8], String> {
        if self.pos + n > self.b.len() {
            return Err("truncated WPU image".into());
        }
        let v = &self.b[self.pos..self.pos + n];
        self.pos += n;
        Ok(v)
    }
    fn u8(&mut self) -> Result<u8, String> {
        Ok(self.raw(1)?[0])
    }
    fn u16(&mut self) -> Result<u16, String> {
        Ok(u16::from_le_bytes(self.raw(2)?.try_into().unwrap()))
    }
    fn u32(&mut self) -> Result<u32, String> {
        Ok(u32::from_le_bytes(self.raw(4)?.try_into().unwrap()))
    }
    fn u64(&mut self) -> Result<u64, String> {
        Ok(u64::from_le_bytes(self.raw(8)?.try_into().unwrap()))
    }
    fn str(&mut self) -> Result<String, String> {
        let n = self.u32()? as usize;
        String::from_utf8(self.raw(n)?.to_vec()).map_err(|_| "bad string in image".to_string())
    }
    /// A count read from the image, bounded by the bytes left (each entry takes at
    /// least `min` bytes), so a corrupt count cannot make us allocate gigabytes.
    fn count(&mut self, min: usize) -> Result<usize, String> {
        let n = self.u32()? as usize;
        if n.saturating_mul(min) > self.b.len() - self.pos {
            return Err("bad count in WPU image".into());
        }
        Ok(n)
    }
}

fn opt(v: u32) -> Option<u32> {
    if v == NULL_PC { None } else { Some(v) }
}

impl Image {
    pub fn needs_float_unit(&self) -> bool {
        self.flags & FLAG_FLOAT_UNIT != 0
    }

    pub fn parse(data: &[u8]) -> Result<Image, String> {
        let mut r = Rd { b: data, pos: 0 };
        if r.raw(4)? != MAGIC {
            return Err("not a WPU image (bad magic)".into());
        }
        let ver = r.u16()?;
        let flags = r.u16()?;
        let _conv = r.u32()?;
        let nsec = r.u32()?;
        if ver != FORMAT_VERSION {
            return Err(format!("unsupported image format version {ver}"));
        }
        let mut img = Image { flags, ..Image::default() };
        let mut comp = None;
        for _ in 0..nsec {
            let sid = r.u32()?;
            let n = r.u32()? as usize;
            let mut s = Rd { b: r.raw(n)?, pos: 0 };
            match sid {
                S_CODE => img.code = s.b.to_vec(),
                S_TYPES => {
                    for _ in 0..s.count(4)? {
                        let (np, nr) = (s.u16()? as usize, s.u16()? as usize);
                        let params = s.raw(np)?.to_vec();
                        let results = s.raw(nr)?.to_vec();
                        img.types.push(FuncType { params, results });
                    }
                }
                S_FUNCS => {
                    for _ in 0..s.count(22)? {
                        let wasm_index = s.u32()?;
                        let entry_pc = s.u32()?;
                        let type_id = s.u16()?;
                        let (_np, _nl, _nr, _ms) = (s.u16()?, s.u32()?, s.u16()?, s.u32()?);
                        img.funcs.push(Func { wasm_index, entry_pc, type_id });
                    }
                }
                S_IMPORTS => {
                    for _ in 0..s.count(18)? {
                        let (wasm_index, type_id, stub_pc) = (s.u32()?, s.u16()?, s.u32()?);
                        let (module, name) = (s.str()?, s.str()?);
                        img.imports.push(Import { wasm_index, type_id, stub_pc, module, name });
                    }
                }
                S_TABLE => {
                    img.table_size = Some(s.u32()?);
                    img.table_max = opt(s.u32()?);
                }
                S_ELEMS => {
                    for _ in 0..s.count(8)? {
                        let off = s.u32()?;
                        let mut es = Vec::new();
                        for _ in 0..s.count(6)? {
                            es.push((s.u32()?, s.u16()?));
                        }
                        img.elems.push((off, es));
                    }
                }
                S_MEMORY => {
                    let mn = s.u32()?;
                    img.memory = Some((mn, opt(s.u32()?)));
                }
                S_GLOBALS => {
                    for _ in 0..s.count(10)? {
                        let (_t, _m) = (s.u8()?, s.u8()?);
                        img.globals.push(Global { init: s.u64()? });
                    }
                }
                S_DATA => {
                    for _ in 0..s.count(8)? {
                        let off = s.u32()?;
                        let n = s.u32()? as usize;
                        img.data.push((off, s.raw(n)?.to_vec()));
                    }
                }
                S_SEGS => {
                    for _ in 0..s.count(4)? {
                        let n = s.u32()? as usize;
                        img.segs.push(s.raw(n)?.to_vec());
                    }
                }
                S_ESEGS => {
                    for _ in 0..s.count(4)? {
                        let mut es = Vec::new();
                        for _ in 0..s.count(6)? {
                            es.push((s.u32()?, s.u16()?));
                        }
                        img.esegs.push(es);
                    }
                }
                S_EXPORTS => {
                    for _ in 0..s.count(9)? {
                        let (kind, index) = (s.u8()?, s.u32()?);
                        img.exports.push(Export { name: s.str()?, kind, index });
                    }
                }
                S_START => img.start = Some(s.u32()?),
                S_COMPONENT => comp = Some((s.str()?, s.str()?)),
                _ => {} // pc map, custom sections: debugging only
            }
        }
        for (i, t) in img.types.iter().enumerate() {
            if t.params.len() > 255 || t.results.len() > 15 {
                return Err(format!("type {i}: too many params/results"));
            }
        }
        if let Some((run, realloc)) = comp {
            let of = |name: &str| img.export_func(name).and_then(|i| Some((i, img.func(i)?.1)));
            match of(&run) {
                Some((_, t)) if t.params.is_empty() && t.results == [I32] => {}
                None if run.is_empty() => {}
                _ => return Err(format!("component: no export {run} that returns an i32")),
            }
            let realloc = match (realloc.is_empty(), of(&realloc)) {
                (true, _) => None,
                (_, Some((i, t))) if t.params == [I32; 4] && t.results == [I32] => Some(i),
                _ => return Err(format!("component: {realloc} is not a realloc")),
            };
            img.component = Some(Component { run, realloc });
        }
        Ok(img)
    }

    /// The code address and type of function `idx` (an import's stub for an import).
    pub fn func(&self, idx: u32) -> Option<(u32, &FuncType)> {
        let (pc, tid) = if let Some(im) =
            self.imports.iter().find(|i| i.wasm_index == idx && i.module != FLOAT_MODULE)
        {
            (im.stub_pc, im.type_id)
        } else {
            let f = self.funcs.iter().find(|f| f.wasm_index == idx)?;
            (f.entry_pc, f.type_id)
        };
        Some((pc, self.types.get(tid as usize)?))
    }

    pub fn export_func(&self, name: &str) -> Option<u32> {
        self.exports.iter().find(|e| e.name == name && e.kind == 0).map(|e| e.index)
    }
}
