// Calendar queue for events scheduled a bounded distance into the future.
#pragma once
#include <vector>

#include "common.h"

namespace hp {

template <class E>
class TimingWheel {
 public:
  void init(Time horizon) {
    size_t n = 1;
    while ((Time)n <= horizon + 1) n <<= 1;
    buckets_.assign(n, {});
    mask_ = n - 1;
    count_ = 0;
  }
  Time horizon() const { return (Time)mask_ - 1; }
  void push(Time t, const E& e) {
    buckets_[t & mask_].push_back(e);
    count_++;
    if (cacheValid_ && t < cacheNext_) cacheNext_ = t;
  }
  std::vector<E>& bucket(Time t) { return buckets_[t & mask_]; }
  // Must be called after removing events from a bucket obtained via bucket().
  void consumed(size_t n) {
    count_ -= n;
    cacheValid_ = false;
  }
  size_t size() const { return count_; }
  // Smallest t' in [from, from+horizon] whose bucket is non-empty (caller guarantees
  // all live events lie in that range), else kTimeInf.
  Time next(Time from) {
    if (count_ == 0) return kTimeInf;
    if (cacheValid_ && cacheFrom_ <= from && from <= cacheNext_) return cacheNext_;
    Time r = kTimeInf;
    for (Time t = from; t <= from + (Time)mask_; t++)
      if (!buckets_[t & mask_].empty()) { r = t; break; }
    cacheValid_ = true;
    cacheFrom_ = from;
    cacheNext_ = r;
    return r;
  }

 private:
  std::vector<std::vector<E>> buckets_;
  size_t mask_ = 0;
  size_t count_ = 0;
  bool cacheValid_ = false;
  Time cacheFrom_ = 0, cacheNext_ = 0;
};

}  // namespace hp
