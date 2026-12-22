// Convert the tab-separated YAGO2s simple Turtle export to LA-RPQ's MM layout.
#include <algorithm>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

namespace fs = std::filesystem;
using Text = std::string_view;
constexpr Text base = "http://yago-knowledge.org/resource/";
constexpr Text header = "%%MatrixMarket matrix coordinate pattern general\n%%GraphBLAS type bool\n";
constexpr int dimensions_width = 64;

bool starts(Text text, Text prefix) {
    return text.substr(0, prefix.size()) == prefix;
}

Text trim(Text text) {
    auto first = text.find_first_not_of(" \t\r");
    if (first == Text::npos) return {};
    return text.substr(first, text.find_last_not_of(" \t\r") - first + 1);
}

uint64_t hash_term(Text term) {
    uint64_t hash = 14695981039346656037ULL;
    for (unsigned char c : term) {
        hash ^= c;
        hash *= 1099511628211ULL;
    }
    return hash ^ (hash >> 32);
}

// Keep one copy of each term. Packed storage and an index of uint32_t IDs
// avoid millions of separate allocations on the full export.
class Vertices {
    static constexpr size_t block_size = 1 << 20;
    std::vector<std::unique_ptr<char[]>> blocks;
    std::vector<uint64_t> locations;
    std::vector<uint32_t> slots = std::vector<uint32_t>(1 << 16);
    size_t offset = block_size;
    std::ofstream mapping;

    Text term_at(uint32_t id) const {
        uint64_t pos = locations[id - 1];
        const char* data = blocks[pos / block_size].get() + pos % block_size;
        uint32_t len;
        std::memcpy(&len, data, sizeof(len));
        return {data + sizeof(len), len};
    }

    size_t find(Text term) const {
        size_t mask = slots.size() - 1;
        size_t pos = hash_term(term) & mask;
        while (slots[pos] && term_at(slots[pos]) != term) pos = (pos + 1) & mask;
        return pos;
    }

public:
    explicit Vertices(const fs::path& path) : mapping(path) {
        if (!mapping) throw std::runtime_error("cannot open " + path.string());
    }

    size_t size() const { return locations.size(); }

    uint32_t get(Text term) {
        size_t pos = find(term);
        if (slots[pos]) return slots[pos];
        if (locations.size() * 4 >= slots.size() * 3) {
            std::vector<uint32_t> previous(slots.size() * 2);
            slots.swap(previous);
            for (auto id : previous) if (id) slots[find(term_at(id))] = id;
            pos = find(term);
        }
        if (term.size() > block_size - sizeof(uint32_t) || size() >= UINT32_MAX) {
            throw std::runtime_error("vertex or graph exceeds converter limits");
        }
        auto len = static_cast<uint32_t>(term.size());
        if (offset + sizeof(len) + len > block_size) {
            blocks.emplace_back(new char[block_size]);
            offset = 0;
        }
        char* dest = blocks.back().get() + offset;
        std::memcpy(dest, &len, sizeof(len));
        std::memcpy(dest + sizeof(len), term.data(), len);
        locations.push_back((blocks.size() - 1) * block_size + offset);
        offset += sizeof(len) + len;
        uint32_t id = size();
        slots[pos] = id;
        mapping << term << ' ' << id << '\n';
        return id;
    }

    void finish() {
        mapping.close();
        if (!mapping) throw std::runtime_error("writing vertex mapping failed");
    }
};

struct Matrix {
    std::string predicate;
    std::ofstream stream;
    uint64_t count = 0;
};

bool schema_predicate(Text token) {
    for (auto prefix : {"rdf:", "rdfs:", "owl:", "skos:",
                        "<http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                        "<http://www.w3.org/2000/01/rdf-schema#",
                        "<http://www.w3.org/2002/07/owl#",
                        "<http://www.w3.org/2004/02/skos/core#"}) {
        if (starts(token, prefix)) return true;
    }
    return false;
}

std::string predicate_name(Text term) {
    if (term.size() < 3 || term.front() != '<' || term.back() != '>') {
        throw std::runtime_error("unexpected predicate: " + std::string(term));
    }
    term = term.substr(1, term.size() - 2);
    auto split = term.find_last_of("/#");
    if (split != Text::npos) term.remove_prefix(split + 1);
    if (term.empty()) throw std::runtime_error("empty predicate name");
    std::string result(term);
    for (char& c : result) {
        if (!(('a' <= c && c <= 'z') || ('A' <= c && c <= 'Z') ||
              ('0' <= c && c <= '9') || c == '_' || c == '-' || c == '.')) c = '_';
    }
    return result;
}

// Normalize absolute YAGO IRIs to the same spelling used by deprefix-sparql.
// Other IRIs and literal terms (including datatype/language) are kept intact.
Text normalize(Text term, std::string& buffer) {
    if (starts(term, "<") && starts(term.substr(1), base)) {
        buffer = "<";
        buffer.append(term.substr(1 + base.size()));
        return buffer;
    }
    return term;
}

int convert(const fs::path& output) {
    if (!fs::create_directory(output)) throw std::runtime_error("output directory must be new");
    Vertices vertices(output / "vertices.txt");
    std::ofstream labels(output / "edges.txt");
    std::unordered_map<std::string, size_t> by_name;
    std::vector<Matrix> matrices;
    std::string line, s_buffer, o_buffer, p_buffer, prev_predicate;
    size_t matrix = 0;
    uint64_t line_number = 0, triples = 0, literal_edges = 0;

    while (std::getline(std::cin, line)) {
        ++line_number;
        Text view = trim(line);
        if (view.empty() || view.front() == '#' || view.front() == '@') continue;
        auto a = view.find('\t'), b = view.find('\t', a + 1), c = view.rfind('\t');
        if (a == Text::npos || b == Text::npos || c <= b || trim(view.substr(c + 1)) != ".") {
            throw std::runtime_error("expected a YAGO triple on line " + std::to_string(line_number));
        }
        Text p = trim(view.substr(a + 1, b - a - 1));
        if (schema_predicate(p)) continue;
        p = normalize(p, p_buffer);
        if (p != prev_predicate) {
            std::string name = predicate_name(p);
            auto [entry, inserted] = by_name.emplace(name, matrices.size());
            matrix = entry->second;
            if (inserted) {
                labels << '<' << name << "> " << matrix + 1 << '\n';
                matrices.push_back({std::string(p), std::ofstream(output / (std::to_string(matrix + 1) + ".txt"))});
                matrices.back().stream << header << std::string(dimensions_width, ' ') << '\n';
            } else if (matrices[matrix].predicate != p) {
                throw std::runtime_error("distinct predicates share local name " + name);
            }
            prev_predicate.assign(p);
        }

        Text s = normalize(trim(view.substr(0, a)), s_buffer);
        Text o = normalize(trim(view.substr(b + 1, c - b - 1)), o_buffer);
        if (s.empty() || o.empty()) throw std::runtime_error("empty RDF term on line " + std::to_string(line_number));
        if (o.front() != '<' && !starts(o, "_:")) ++literal_edges;
        auto from = vertices.get(s);
        auto to = vertices.get(o);
        auto& m = matrices[matrix];
        m.stream << from << ' ' << to << '\n';
        ++m.count;
        ++triples;
    }
    if (!std::cin.eof() || !triples) throw std::runtime_error("no complete triples read");

    for (auto& m : matrices) {
        m.stream.seekp(header.size());
        std::string n = std::to_string(vertices.size());
        m.stream << std::left << std::setw(dimensions_width) << n + " " + n + " " + std::to_string(m.count) << '\n';
        m.stream.close();
        if (!m.stream) throw std::runtime_error("writing predicate matrix failed: " + m.predicate);
    }
    vertices.finish();
    labels.close();
    if (!labels) throw std::runtime_error("writing predicate mapping failed");
    std::cout << vertices.size() << " vertices, " << triples << " edge rows ("
              << literal_edges << " to literals or prefixed terms), " << matrices.size() << " predicates\n";
    return 0;
}

int main(int argc, char** argv) {
    if (argc != 2) {
        std::cerr << "usage: yago2s-full-mm OUTPUT < yago-2.5.3-turtle-simple.ttl\n";
        return 2;
    }
    std::ios::sync_with_stdio(false);
    try {
        return convert(argv[1]);
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
