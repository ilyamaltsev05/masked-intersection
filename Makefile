CC = gcc

all:
	mkdir -p ./build
	$(CC) -Wall -Wextra -Werror -O3 -march=native -I/usr/local/include/suitesparse ./src/masked_states.c -o ./build/masked -lgraphblas -llagraph -llagraphx
	$(CC) -Wall -Wextra -Werror -O3 -march=native -I/usr/local/include/suitesparse ./src/straightforward.c -o ./build/straight -lgraphblas -llagraph -llagraphx
