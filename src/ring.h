// Growable power-of-two ring buffer (deque replacement without per-block allocation).
#pragma once
#include <cstddef>
#include <vector>

namespace hp {

template <class T>
class Ring {
 public:
  Ring() : buf_(64), mask_(63) {}
  bool empty() const { return head_ == tail_; }
  size_t size() const { return tail_ - head_; }
  T& front() { return buf_[head_ & mask_]; }
  T& back() { return buf_[(tail_ - 1) & mask_]; }
  const T& operator[](size_t i) const { return buf_[(head_ + i) & mask_]; }
  void push_back(const T& v) {
    if (size() == buf_.size()) grow();
    buf_[tail_++ & mask_] = v;
  }
  void push_front(const T& v) {
    if (size() == buf_.size()) grow();
    buf_[--head_ & mask_] = v;
  }
  void pop_back() { --tail_; }
  void pop_front() { ++head_; }
  void clear() { head_ = tail_ = 0; }

 private:
  void grow() {
    std::vector<T> nb(buf_.size() * 2);
    size_t n = size();
    for (size_t i = 0; i < n; i++) nb[i] = buf_[(head_ + i) & mask_];
    buf_.swap(nb);
    mask_ = buf_.size() - 1;
    head_ = 0;
    tail_ = n;
  }
  std::vector<T> buf_;
  size_t mask_;
  size_t head_ = 0, tail_ = 0;  // monotonically increasing (wrap is harmless)
};

}  // namespace hp
