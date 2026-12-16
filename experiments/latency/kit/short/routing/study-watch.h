// Private replay counters: one record per active QP, never a full packet log.
#pragma once
#include <array>
#include <cstdint>
#include <stdexcept>
#include <unordered_map>
namespace study {
using U=uint64_t;
struct Witness {
    unsigned count=0;
    std::array<unsigned,3> node{}, port{}, hits{};
    std::array<U,7> bytes{};
    U packets=0,next=0;
    void bound(unsigned sw,unsigned dev) {
        unsigned i=0;
        while(i<count && node[i]!=sw)++i;
        if(i==count) {
            if(count==3)throw std::runtime_error("extra adaptive hop");
            node[i]=sw;
            port[i]=dev;
            ++count;
        }
        if(dev!=port[i])throw std::runtime_error("adaptive QP changed path");
        ++hits[i];
    }
};
inline std::unordered_map<U,Witness>& live(){
    static std::unordered_map<U,Witness> data;
    return data;
}
inline Witness& at(unsigned src,unsigned dst,unsigned sport) {
    return live().at((U(src)<<32)|(U(dst)<<16)|sport);
}
}
