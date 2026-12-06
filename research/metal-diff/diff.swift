// GPU change detection for Sidetab: per-16x16-block dirty flags and per-row hashes (for scroll
// matching) between two 2400x1600 BGRA IOSurfaces, on Metal. No display or capture involved.
// Usage: swiftc -O diff.swift -o diff && ./diff
import Foundation
import Metal
import IOSurface

let W = 2400, H = 1600, B = 16
let src = """
#include <metal_stdlib>
using namespace metal;
kernel void blockdiff(texture2d<uint, access::read> a [[texture(0)]],
                      texture2d<uint, access::read> b [[texture(1)]],
                      device atomic_uint* dirty [[buffer(0)]],
                      device atomic_uint* rowhash [[buffer(1)]],
                      constant uint& bw [[buffer(2)]],
                      uint2 gid [[thread_position_in_grid]]) {
  if (gid.x >= a.get_width() || gid.y >= a.get_height()) return;
  uint4 pa = a.read(gid), pb = b.read(gid);
  if (any(pa != pb)) atomic_store_explicit(&dirty[(gid.y / 16) * bw + gid.x / 16], 1u, memory_order_relaxed);
  // Row hash of the new frame: order-independent sum of a per-pixel mix (good enough to match rows).
  uint v = (pb.x | (pb.y << 8) | (pb.z << 16)) * 2654435761u ^ (gid.x * 40503u);
  atomic_fetch_add_explicit(&rowhash[gid.y], v, memory_order_relaxed);
}
"""
let dev = MTLCreateSystemDefaultDevice()!
let lib = try! dev.makeLibrary(source: src, options: nil)
let pso = try! dev.makeComputePipelineState(function: lib.makeFunction(name: "blockdiff")!)
let queue = dev.makeCommandQueue()!
func surface() -> IOSurface {
  IOSurface(properties: [.width: W, .height: H, .bytesPerElement: 4, .bytesPerRow: W * 4,
                         .pixelFormat: 0x42475241 /* BGRA */])!
}
func texture(_ s: IOSurface) -> MTLTexture {
  let d = MTLTextureDescriptor.texture2DDescriptor(pixelFormat: .rgba8Uint, width: W, height: H, mipmapped: false)
  d.usage = [.shaderRead]; d.storageMode = .shared
  return dev.makeTexture(descriptor: d, iosurface: s, plane: 0)!
}
func fill(_ s: IOSurface, seed: UInt32) {
  s.lock(options: [], seed: nil)
  let p = s.baseAddress.assumingMemoryBound(to: UInt32.self)
  for i in 0..<(W * H) { p[i] = UInt32(truncatingIfNeeded: i &* 2654435761) ^ (i % 977 == 0 ? seed : 0) }
  s.unlock(options: [], seed: nil)
}
let bw = W / B, bh = H / B
let dirty = dev.makeBuffer(length: bw * bh * 4, options: .storageModeShared)!
let rows = dev.makeBuffer(length: H * 4, options: .storageModeShared)!
func run(_ a: MTLTexture, _ b: MTLTexture) -> Double {
  let t0 = DispatchTime.now().uptimeNanoseconds
  let cb = queue.makeCommandBuffer()!
  let bl = cb.makeBlitCommandEncoder()!
  bl.fill(buffer: dirty, range: 0..<dirty.length, value: 0); bl.fill(buffer: rows, range: 0..<rows.length, value: 0); bl.endEncoding()
  let e = cb.makeComputeCommandEncoder()!
  e.setComputePipelineState(pso); e.setTexture(a, index: 0); e.setTexture(b, index: 1)
  e.setBuffer(dirty, offset: 0, index: 0); e.setBuffer(rows, offset: 0, index: 1)
  var w = UInt32(bw); e.setBytes(&w, length: 4, index: 2)
  e.dispatchThreads(MTLSize(width: W, height: H, depth: 1), threadsPerThreadgroup: MTLSize(width: 32, height: 8, depth: 1))
  e.endEncoding(); cb.commit(); cb.waitUntilCompleted()
  // Read back the bitmask on the CPU, as the encoder would.
  let p = dirty.contents().assumingMemoryBound(to: UInt32.self)
  var n = 0; for i in 0..<(bw * bh) { n += Int(p[i]) }
  precondition(n >= 0)
  return Double(DispatchTime.now().uptimeNanoseconds - t0) / 1e6
}
func pct(_ v: [Double], _ p: Double) -> Double { let s = v.sorted(); return s[Int(Double(s.count - 1) * p)] }
// 1) Pool of 5 surfaces (like SCK queueDepth 5), textures cached per surface.
let pool = (0..<5).map { _ in surface() }
for (i, s) in pool.enumerated() { fill(s, seed: UInt32(i)) }
let tex = pool.map(texture)
var times: [Double] = []
for i in 0..<600 { times.append(run(tex[i % 5], tex[(i + 1) % 5])) }
print(String(format: "pooled surfaces, cached textures: p50 %.3f ms  p95 %.3f ms  (600 diffs, 2400x1600, incl. commit+wait+readback)", pct(times, 0.5), pct(times, 0.95)))
// 2) A brand-new surface and texture every frame (worst case: nothing cached).
times = []
var prev = tex[0]
for i in 0..<60 {
  let s = surface(); fill(s, seed: UInt32(i)); let t = texture(s)
  times.append(run(prev, t)); prev = t
}
print(String(format: "new surface+texture every frame:  p50 %.3f ms  p95 %.3f ms", pct(times, 0.5), pct(times, 0.95)))
