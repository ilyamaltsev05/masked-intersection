#include <GraphBLAS.h>
#include <LAGraph.h>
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
            fprintf(stderr, "failed reading matrix %d of automaton %d", i + 1, automaton_number);
            return code;
        }
        fclose(f);
    }

    return code;
}


void band(void *z, const void *x, const void *y)
{
    *((bool *) z) = ((*(int64_t *) x) & (*(int64_t *) y)) != 0;
}


int main(int argc, char **argv)
{
    char *endptr = NULL;
    long labels = argc > 1 ? strtol(argv[1], &endptr, 10) : 0;
    if (labels < 1 || labels > 64 || *endptr != '\0' || argc != 2 * labels + 2)
    {
        error("usage: tensor N first_matrix... second_matrix...\n");
        return 1;
    }
    int decomposition_size = (int) labels;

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

    GrB_Matrix *first_decomp = malloc(sizeof(GrB_Matrix) * decomposition_size);
    if (!first_decomp) { error("failed to allocate for graph decomposition"); return 1; }

    GrB_Matrix *second_decomp = malloc(sizeof(GrB_Matrix) * decomposition_size);
    if (!second_decomp) { error("failed to allocate for query decomposition"); return 2; }

    if (load_dfa(argv, decomposition_size, 1, first_decomp)) { return 1; }
    if (load_dfa(argv, decomposition_size, 2, second_decomp)) { return 2; }

    GrB_Index first_states, second_states;
    TRY(GrB_Matrix_nrows(&first_states, first_decomp[0]), code,
        "Failed to retrieve number of states in first automaton");
    TRY(GrB_Matrix_nrows(&second_states, second_decomp[0]), code,
        "Failed to retrieve number of states in second automaton");
    GrB_Index intersection_states = first_states * second_states;

    GrB_Matrix first_dfa, second_dfa;

    TRY(GrB_Matrix_new(&first_dfa, GrB_INT64, first_states, first_states), code,
        "Failed to allocate label matrix of first automaton");
    TRY(GrB_Matrix_new(&second_dfa, GrB_INT64, second_states, second_states), code,
        "Failed to allocate label matrix of second automaton");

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

    GrB_Matrix result;
    TRY(GrB_Matrix_new(&result, GrB_INT64, intersection_states, intersection_states),
        code, "Failed to allocate matrix for result");

    struct timespec start;
    clock_gettime(CLOCK_MONOTONIC, &start);
    TRY(GrB_kronecker(result, NULL, NULL, GrB_BAND_INT64, first_dfa, second_dfa, NULL),
        code, "Failed to evaluate kronecker");

    struct timespec end;
    clock_gettime(CLOCK_MONOTONIC, &end);
    double diff = (end.tv_sec - start.tv_sec)
                + (end.tv_nsec - start.tv_nsec) / 1e9;

    GrB_free(&first_dfa);
    GrB_free(&second_dfa);
    GrB_free(&result);

    LAGraph_Finalize(NULL);
    GrB_finalize();
    printf("%.9f\n", diff);
    return 0;
}
