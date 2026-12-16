// Compiled only into the kit's private ns-3 library. QP identifiers belong
// to one process/cell. Both the source NIC and every downstream egress are fixed.
#pragma once
#include <cstdlib>
#include <cstdint>
#include <fstream>
#include <stdexcept>
#include <unordered_map>

namespace aidc {
inline uint64_t key(uint32_t a,uint32_t b,uint32_t port,uint32_t node) {
    if ((a|b|port|node)>65535) throw std::out_of_range("invalid route key");
    return (uint64_t(a)<<48) | (uint64_t(b)<<32) | (uint64_t(port)<<16) | node;
}
inline uint32_t egress(uint32_t a,uint32_t b,uint32_t port,uint32_t node) {
    static const auto routes=[] {
        std::unordered_map<uint64_t,uint32_t> table;
        const char* file=std::getenv("AS_AIDC_ROUTES");
        if (!file) throw std::runtime_error("AS_AIDC_ROUTES is required");
        std::ifstream input(file);
        uint32_t src,dst,sport,u,dev;
        while (input>>src>>dst>>sport>>u>>dev) {
            if (!dev || !table.emplace(key(src,dst,sport,u),dev).second)
                throw std::runtime_error("invalid or repeated route entry");
        }
        if (!input.eof() || table.empty()) throw std::runtime_error("invalid path table");
        return table;
    }();
    auto it=routes.find(key(a,b,port,node));
    if (it==routes.end()) throw std::runtime_error("unplanned source, QP or switch");
    return it->second;
}
}
