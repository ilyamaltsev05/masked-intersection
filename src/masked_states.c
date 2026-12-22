#include <GraphBLAS.h>
#include <LAGraph.h>
#include <LAGraphX.h>
#include <stdio.h>
#include <unistd.h>
#include <stdlib.h>
#include <time.h>


#define error(x) fprintf(stderr, "%s", x)


#define TRY(expr, code, error_msg) \
    code = (expr); \
    if (code != GrB_SUCCESS) \
    { \
        error(error_msg); \
        return code; \
    } \


uint64_t second_states_size = 0;


int load_dfa(char **argv, int labels, int automaton_number, GrB_Matrix *A)
{
    FILE *f;
    GrB_Info code = GrB_SUCCESS;
    int offset = labels * (automaton_number - 1) + 2;

    for (int i = 0; i < labels; i++)
    {
        f = fopen(argv[offset + i], "r");
        code = LAGraph_MMRead(A + i, f, NULL);
        if (code != GrB_SUCCESS)
        {
            fprintf(stderr, "failed reading matrix %d of automaton %d, code:%d", i + 1, automaton_number, code);
            return code;
        }
        fclose(f);
    }

    return code;
}

// states are represented as a full number_of_sources * 1 vector with values being ids of source vertices
int load_states(char **argv, int offset, GrB_Matrix *V)
{
    FILE *f;
    GrB_Info code = GrB_SUCCESS;

    f = fopen(argv[offset], "r");
    if (!f) { error("Failed to open states vector of first automaton\n"); return 1; }
    code = LAGraph_MMRead(V, f, NULL);
    fclose(f);
    if (code != GrB_SUCCESS)
    {
        error("failed reading states of first automaton\n");
        return code;
    }

    f = fopen(argv[offset + 1], "r");
    if (!f) { error("Failed to open states vector of second automaton"); return 1; }
    code = LAGraph_MMRead(V + 1, f, NULL);
    fclose(f);
    if (code != GrB_SUCCESS)
    {
        error("failed reading states of second automaton");
        return code;
    }

    return code;
}


void f(void *z, const void *x, const void *y)
{
    int64_t a = *((int64_t *) x);
    int64_t b = *((int64_t *) y);
    *((int64_t *) z) = (a - 1) * second_states_size + (b - 1);
}


void sel(void *z, const void *x, GrB_Index i, GrB_Index j, const void *y)
{
    (void)i;
    (void)j;
    (void)y;
    *((bool *)z) = (*((int64_t *)x) != 0);
}

void band(void *z, const void *x, const void *y)
{
    *((bool *) z) = ((*(int64_t *) x) & (*(int64_t *) y)) != 0;
}


int main(int argc, char **argv)
{
    char *endptr = NULL;
    long labels = argc > 1 ? strtol(argv[1], &endptr, 10) : 0;
    if (labels < 1 || labels > 64 || *endptr != '\0' ||
        (argc != 2 * labels + 4 && argc != 2 * labels + 5))
    {
        error("usage: masked N first_matrix... second_matrix... first_states second_states [output]\n");
        return 1;
    }
    int decomposition_size = (int) labels;
    const char *output_path = argc == 2 * labels + 5 ? argv[2 * labels + 4] : NULL;

#ifdef BENCHMARK_GRAPHBLAS_CACHE_PATH
    if (setenv("GRAPHBLAS_CACHE_PATH", BENCHMARK_GRAPHBLAS_CACHE_PATH, 1) != 0)
    {
        perror("setenv GRAPHBLAS_CACHE_PATH");
        return 1;
    }
#endif
    GrB_init(GrB_BLOCKING);
    LAGraph_Init(NULL);

    GrB_Info code;

    // load dfas

    GrB_Matrix *first_decomp = malloc(sizeof(GrB_Matrix) * decomposition_size);
    if (!first_decomp) { error("failed to allocate for graph decomposition"); return 1; }

    GrB_Matrix *second_decomp = malloc(sizeof(GrB_Matrix) * decomposition_size);
    if (!second_decomp) { error("failed to allocate for query decomposition"); return 2; }

    if (load_dfa(argv, decomposition_size, 1, first_decomp)) { return 1; }
    if (load_dfa(argv, decomposition_size, 2, second_decomp)) { return 2; }

    GrB_Matrix *states;
    states = malloc(sizeof(GrB_Matrix) * 2);
    if (!states) { error("Failed to allocate for states"); return 1; }
    TRY(load_states(argv, 2 + 2 * decomposition_size, states), code,
        "Failed to load states vectors");

    GrB_Index nrows_states_first, nrows_states_second;
    TRY(GrB_Matrix_nrows(&nrows_states_first, states[0]), code,
        "Failed to retrieve number of states in first automaton");
    TRY(GrB_Matrix_nrows(&nrows_states_second, states[1]), code,
        "Failed to retrieve number of states in second automaton");

    GrB_Matrix start_states;
    GrB_Index nrows_start_states = nrows_states_first * nrows_states_second;
    TRY(GrB_Matrix_nrows(&second_states_size, second_decomp[0]), code,
                        "Failed to retrieve number of states in second automaton");

    GrB_BinaryOp states_mul = malloc(sizeof(GrB_BinaryOp));
    if (states_mul == NULL) { error("Failed to allocate binary op states_mul"); return -1; }

    TRY(GrB_BinaryOp_new(&states_mul, &f, GrB_INT64, GrB_INT64, GrB_INT64), code,
        "Failed to created binary op states_mul");

    TRY(GrB_Matrix_new(&start_states, GrB_INT64, nrows_start_states, 1), code,
        "Failed to allocate matrix for start states");

    TRY(GrB_kronecker(start_states, NULL, NULL, states_mul, states[0], states[1], NULL), code,
        "Failed to compute Kronecker product for start states in intersection");

    GrB_Index first_size, second_size, intersection_states;
    TRY(GrB_Matrix_nrows(&first_size, first_decomp[0]), code, "Failed to retrieve number of states in first automaton");
    TRY(GrB_Matrix_nrows(&second_size, second_decomp[0]), code, "Failed to retrieve number of states in second automaton");
    intersection_states = first_size * second_size;

    GrB_Matrix T;
    TRY(GrB_Matrix_new(&T, GrB_BOOL, intersection_states, intersection_states), code,
        "Failed to allocate boolean matrix of intersection");

    GrB_Matrix first_dfa, second_dfa;

    TRY(GrB_Matrix_new(&first_dfa, GrB_INT64, first_size, first_size), code,
        "Failed to allocate label matrix of first automaton");
    TRY(GrB_Matrix_new(&second_dfa, GrB_INT64, second_size, second_size), code,
        "Failed to allocate label matrix of second automaton");

    GrB_BinaryOp bitwise_and = malloc(sizeof(GrB_BinaryOp));
    if (!bitwise_and) { error("Failed to allocate proper bitwise and for kronecker with selector"); return 1; }
    TRY(GrB_BinaryOp_new(&bitwise_and, &band, GrB_BOOL, GrB_INT64, GrB_INT64), code,
        "Failed to create bitwise and binop");

    GrB_Scalar two;
    TRY(GrB_Scalar_new(&two, GrB_INT64), code, "Failed to allocate scalar 2 for merging automata matrices");
    TRY(GrB_Scalar_setElement_INT64(two, 2), code, "Failed to set scalar's value");

    for (int i = 0; i < decomposition_size; i++)
    {
        TRY(GrB_Matrix_apply_BinaryOp2nd_Scalar(first_dfa, NULL, NULL, GrB_TIMES_INT64, first_dfa, two, NULL),
            code, "Failed to shift first dfa decomposition element");
        TRY(GrB_eWiseAdd(first_dfa, NULL, NULL, GrB_PLUS_INT64, first_dfa, first_decomp[i], NULL),
            code, "Failed to merge another label into first automaton matrix");
        GrB_free(first_decomp + i);

        TRY(GrB_Matrix_apply_BinaryOp2nd_Scalar(second_dfa, NULL, NULL, GrB_TIMES_INT64, second_dfa, two, NULL),
            code, "Failed to shift second dfa decomposition element");
        TRY(GrB_eWiseAdd(second_dfa, NULL, NULL, GrB_PLUS_INT64, second_dfa, second_decomp[i], NULL),
            code, "Failed to merge another label into second automaton matrix");
        GrB_free(second_decomp + i);
    }
    GrB_free(&two);

    free(first_decomp);
    free(second_decomp);

    //GxB_Matrix_fprint(second_dfa, "graph", GxB_SHORT, stdout);

    GrB_Scalar thunk_scalar = NULL;
    TRY(GrB_Scalar_new (&thunk_scalar, GrB_BOOL), code, "Failed to allocate false scalar");
    TRY(GrB_Scalar_setElement_BOOL (thunk_scalar, false), code, "Failed to set false scalar's value");

    struct timespec start;
    clock_gettime(CLOCK_MONOTONIC, &start);

    TRY(GrB_kronecker_sel (T, NULL, NULL, bitwise_and,
        first_dfa, second_dfa, NULL, GrB_VALUENE_BOOL, thunk_scalar), code, "Failed Kronecker with selector");

    //GxB_Matrix_fprint (T, "T", GxB_SHORT, stdout);

    // BFS over the intersection graph, written in linear algebra form.
    // Let s be the boolean vector of start states and T the boolean transition
    // matrix of the intersection, then BFS is the iteration
    //     q_0     = s
    //     q_{k+1} = (q_k T) AND NOT r_k
    //     r_{k+1} = r_k OR q_{k+1}
    // where q_k is the frontier of states at distance k and r_k the states
    // reached so far. When q_k becomes empty, r_k = s T* is the reachability
    // closure of the start states.
    GrB_Index nstart;
    TRY(GrB_Matrix_nvals(&nstart, start_states), code,
        "Failed to retrieve number of start states");

    GrB_Index *sid = malloc(nstart * sizeof(GrB_Index));
    if (!sid) { error("Failed to allocate start state indices"); return 1; }
    int64_t *sv = malloc(nstart * sizeof(int64_t));
    if (!sv) { error("Failed to allocate start state values"); return 1; }

    TRY(GrB_Matrix_extractTuples_INT64(NULL, NULL, sv, &nstart, start_states), code,
        "Failed to extract start state tuples");
    for (GrB_Index k = 0; k < nstart; k++) sid[k] = (GrB_Index) sv[k];
    free(sv);

    GrB_Vector reachable, frontier, nxt;
    TRY(GrB_Vector_new(&reachable, GrB_BOOL, intersection_states), code,
        "Failed to allocate vector of reachable states");
    TRY(GrB_Vector_new(&frontier, GrB_BOOL, intersection_states), code,
        "Failed to allocate BFS frontier vector");
    TRY(GrB_Vector_new(&nxt, GrB_BOOL, intersection_states), code,
        "Failed to allocate next BFS frontier vector");

    // frontier = s: every start-state tuple has the same true value.
    GrB_Scalar one;
    TRY(GrB_Scalar_new(&one, GrB_BOOL), code, "Failed to allocate start-state value");
    TRY(GrB_Scalar_setElement_BOOL(one, true), code, "Failed to set start-state value");
    TRY(GxB_Vector_build_Scalar(frontier, sid, one, nstart), code,
        "Failed to build BFS frontier from start states");
    GrB_free(&one);
    free(sid);

    // reachable = frontier = start states
    TRY(GrB_Vector_eWiseAdd_BinaryOp(reachable, NULL, NULL, GrB_LOR, frontier, frontier, NULL), code,
        "Failed to initialise reachable states with start states");

    GrB_Index nfrontier;
    for (;;)
    {
        TRY(GrB_Vector_nvals(&nfrontier, frontier), code,
            "Failed to retrieve number of states in BFS frontier");
        if (nfrontier == 0) { break; }

        // nxt = q_k T  (all states one transition away from the frontier)
        TRY(GrB_vxm(nxt, NULL, NULL, GrB_LOR_LAND_SEMIRING_BOOL, frontier, T, NULL), code,
            "Failed to advance BFS frontier over intersection graph");

        // frontier = q_{k+1} = nxt AND NOT reachable  (drop already reached states)
        TRY(GrB_Vector_eWiseMult_BinaryOp(frontier, reachable, NULL, GrB_LAND, nxt, nxt, GrB_DESC_RSC), code,
            "Failed to remove already reachable states from BFS frontier");

        // reachable = r_{k+1} = r_k OR q_{k+1}
        TRY(GrB_Vector_eWiseAdd_BinaryOp(reachable, NULL, NULL, GrB_LOR, reachable, frontier, NULL), code,
            "Failed to merge BFS frontier into reachable states");
    }
    GrB_free(&frontier);
    GrB_free(&nxt);

    GrB_Matrix Mask;
    TRY(GrB_Matrix_new(&Mask, GrB_BOOL, intersection_states, intersection_states), code,
        "Failed to allocate mask matrix");

    GrB_Matrix diag, temp;
    TRY(GrB_Matrix_new(&diag, GrB_BOOL, intersection_states, intersection_states), code,
        "Failed to allocate diagonal matrix to get mask");
    TRY(GrB_Matrix_new(&temp, GrB_BOOL, intersection_states, intersection_states), code,
        "Failed to allocate temporary matrix to get mask");
    TRY(GxB_Matrix_diag(diag, reachable, 0, NULL), code,
        "Failed to form diagonal matrix from vector of reachable states");
    GrB_free(&reachable);

    TRY(GrB_mxm(temp, NULL, NULL, GrB_LAND_LOR_SEMIRING_BOOL, diag, T, NULL), code,
        "Failed mxm to get Mask");
    GrB_free(&T);
    TRY(GrB_mxm(Mask, NULL, NULL, GrB_LAND_LOR_SEMIRING_BOOL, temp, diag, NULL), code,
        "Failed mxm to get Mask");
    GrB_free(&diag); GrB_free(&temp);

    GrB_Matrix result;
    TRY(GrB_Matrix_new(&result, GrB_INT64, intersection_states, intersection_states),
        code, "Failed to allocate matrix for result");

    TRY(GrB_kronecker(result, Mask, NULL, GrB_BAND_INT64, first_dfa, second_dfa, GrB_NULL),
        code, "Failed final Kronecker with mask");

    struct timespec end;
    clock_gettime(CLOCK_MONOTONIC, &end);
    double seconds = (end.tv_sec - start.tv_sec)
                   + (end.tv_nsec - start.tv_nsec) / 1e9;

    //GxB_Matrix_fprint(result, "result", GxB_SHORT, stdout);

    int status = 0;
    if (output_path)
    {
        FILE *res = fopen(output_path, "w");
        if (!res)
        {
            perror(output_path);
            status = 1;
        }
        else
        {
            code = LAGraph_MMWrite(result, res, NULL, NULL);
            if (fclose(res) != 0 || code != GrB_SUCCESS)
            {
                fprintf(stderr, "failed to write %s\n", output_path);
                status = 1;
            }
        }
    }

    LAGraph_Finalize(NULL);
    GrB_finalize();
    if (status == 0) { printf("%.9f\n", seconds); }
    return status;
}
