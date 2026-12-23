package com.andresmarpz.sidetab

/**
 * Pending tablet input for the dedicated input sender thread. Pointer down/up, right click and
 * scroll sums are never dropped and keep their order. Every move is kept until [MERGE_BEHIND]
 * events wait, which means the socket is behind; then a new move replaces a waiting newest move.
 * Adjacent scrolls add their sums. Not thread-safe: the sender guards it with its own lock.
 */
class InputSlot {
    var type = 0
    var phase = 0
    var x = 0f
    var y = 0f
    var timeNanos = 0L
}

class InputQueue(initialCapacity: Int = 128) {
    private var capacity = maxOf(16, initialCapacity)
    private var types = IntArray(capacity)
    private var phases = IntArray(capacity)
    private var xs = FloatArray(capacity)
    private var ys = FloatArray(capacity)
    private var times = LongArray(capacity)
    private var head = 0
    private var count = 0

    fun size(): Int = count

    fun isEmpty(): Boolean = count == 0

    fun enqueuePointer(phase: Int, x: Float, y: Float, timeNanos: Long) {
        if (phase == PHASE_MOVE && count >= MERGE_BEHIND) {
            val tail = indexOf(count - 1)
            if (types[tail] == TYPE_POINTER && phases[tail] == PHASE_MOVE) {
                xs[tail] = x
                ys[tail] = y
                times[tail] = timeNanos
                return
            }
        }
        append(TYPE_POINTER, phase, x, y, timeNanos)
    }

    fun enqueueScroll(dx: Float, dy: Float, timeNanos: Long) {
        if (dx == 0f && dy == 0f) return
        if (count > 0) {
            val tail = indexOf(count - 1)
            if (types[tail] == TYPE_SCROLL) {
                xs[tail] += dx
                ys[tail] += dy
                times[tail] = timeNanos
                return
            }
        }
        append(TYPE_SCROLL, 0, dx, dy, timeNanos)
    }

    fun enqueueRightClick(x: Float, y: Float, timeNanos: Long) {
        append(TYPE_RIGHT_CLICK, 0, x, y, timeNanos)
    }

    fun poll(out: InputSlot): Boolean {
        if (count == 0) return false
        val at = head
        out.type = types[at]
        out.phase = phases[at]
        out.x = xs[at]
        out.y = ys[at]
        out.timeNanos = times[at]
        head = (head + 1) % capacity
        count--
        if (count == 0) head = 0
        return true
    }

    fun clear() {
        head = 0
        count = 0
    }

    private fun append(type: Int, phase: Int, x: Float, y: Float, timeNanos: Long) {
        if (count == capacity) grow()
        val at = indexOf(count)
        types[at] = type
        phases[at] = phase
        xs[at] = x
        ys[at] = y
        times[at] = timeNanos
        count++
    }

    private fun indexOf(offset: Int): Int = (head + offset) % capacity

    private fun grow() {
        val newCapacity = capacity * 2
        val newTypes = IntArray(newCapacity)
        val newPhases = IntArray(newCapacity)
        val newXs = FloatArray(newCapacity)
        val newYs = FloatArray(newCapacity)
        val newTimes = LongArray(newCapacity)
        for (offset in 0 until count) {
            val from = indexOf(offset)
            newTypes[offset] = types[from]
            newPhases[offset] = phases[from]
            newXs[offset] = xs[from]
            newYs[offset] = ys[from]
            newTimes[offset] = times[from]
        }
        capacity = newCapacity
        types = newTypes
        phases = newPhases
        xs = newXs
        ys = newYs
        times = newTimes
        head = 0
    }

    companion object {
        const val TYPE_POINTER = 0
        const val TYPE_SCROLL = 1
        const val TYPE_RIGHT_CLICK = 2
        const val PHASE_MOVE = 1
        /** More than the history samples of one touch event, which arrive in a tight loop. */
        const val MERGE_BEHIND = 32
    }
}
