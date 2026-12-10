execute_process(COMMAND "${GIT}" apply --reverse --check --whitespace=nowarn "${PATCH}"
                RESULT_VARIABLE already_applied ERROR_QUIET)
if(NOT already_applied STREQUAL "0")
    execute_process(COMMAND "${GIT}" apply --whitespace=nowarn "${PATCH}"
                    COMMAND_ERROR_IS_FATAL ANY)
endif()
