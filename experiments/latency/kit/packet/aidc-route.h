// Only the dedicated replay build uses this header. Keep just the live QPs:
// caching every packet/route of a full 1F1B schedule would dwarf the network.
#pragma once
#include <array>
#include <cstdint>
#include <stdexcept>
#include <unordered_map>

namespace aidc {
struct Route {
    unsigned hops=0;
    std::array<unsigned,4> node{}, port{}, hits{};
};
inline uint64_t route_key(unsigned a,unsigned b,unsigned p) {
    if ((a|b|p)>65535) throw std::out_of_range("QP key");
    return (uint64_t(a)<<32)|(uint64_t(b)<<16)|p;
}
inline std::unordered_map<uint64_t,Route>& live() {
    static std::unordered_map<uint64_t,Route> routes;
    return routes;
}
inline uint32_t egress(uint32_t a,uint32_t b,uint32_t port,uint32_t node) {
    auto& r=live().at(route_key(a,b,port));
    for(unsigned i=0;i<r.hops;++i) if (r.node[i]==node) {
        ++r.hits[i];
        return r.port[i];
    }
    throw std::runtime_error("data outside planned path");
}
}
