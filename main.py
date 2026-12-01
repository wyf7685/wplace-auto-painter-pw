from time import perf_counter

lazy from app.__main__ import main

if __name__ == "__main__":
    startup_marks = [("python_entry", perf_counter())]
    main(startup_marks)
